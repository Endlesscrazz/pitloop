"""Hermetic durable-evidence outcomes and three-consumer regression tests."""

from datetime import datetime, timezone
import json
import sqlite3
import unittest

from ocx.evals import evaluate_harness_suite
from ocx.outcomes import collect_outcomes, summarize_outcomes
from ocx.router import suggest_route
from ocx.routing_calibration import calibrate_routing
from ocx.schema import OcxConfig, SQLITE_DDL

NOW = "2026-12-01T12:00:00Z"


def seed_strict_verification(conn, project, task_id, *, head_sha="head", fingerprint=None):
    attempt, created = conn.execute(
        "SELECT attempt_id, updated_at FROM tasks WHERE project=? AND task_id=?",
        (project, task_id)).fetchone()
    conn.execute("""INSERT INTO verifications
        (project,task_id,base_sha,head_sha,passed,checks_json,created_at,attempt_id,
         strict_checks,relaxed_flags_json,contract_fingerprint)
        VALUES (?,?,'base',?,1,'[]',?,?,1,'{}',?)""",
        (project, task_id, head_sha, created, attempt, fingerprint))
    conn.commit()


def seed_verified(conn, project, task_id, *, rounds=1, fingerprint=None):
    """Seed actual strict Stage 1 and independent critic rows for consumer fixtures."""
    seed_strict_verification(conn, project, task_id, fingerprint=fingerprint)
    executor, tier, attempt, created = conn.execute(
        "SELECT executor, tier, attempt_id, updated_at FROM tasks WHERE project=? AND task_id=?",
        (project, task_id)).fetchone()
    if tier == 1:
        return
    for number in range(1, max(1, rounds) + 1):
        conn.execute("""INSERT INTO critic_reviews
            (project,task_id,base_sha,head_sha,round_num,reviewer,model,verdict,summary,
             created_at,attempt_id,contract_fingerprint,enforce_opposite_vendor)
            VALUES (?,?,'base','head',?,?,'m',?,'review',?,?,?,1)""",
            (project, task_id, number, 'codex' if executor in ('claude', 'sonnet', 'opus', 'haiku') or executor.startswith('claude-') else 'claude',
             'approve' if number == max(1, rounds) else 'changes_requested', created, attempt, fingerprint))
    conn.commit()


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(SQLITE_DDL)
        self.addCleanup(self.conn.close)

    def task(self, tid, *, state="ready_to_merge", tier=2, lane="claude", rounds=0, verified=False):
        self.conn.execute("""INSERT INTO tasks
            (project,task_id,repo_root,branch,base_ref,goal,state,tier,executor,review_rounds,created_at,updated_at)
            VALUES ('p',?,'/missing','b','main','g',?,?,?,?,?,?)""", (tid,state,tier,lane,rounds,NOW,NOW))
        if verified:
            seed_verified(self.conn, 'p', tid, rounds=rounds, fingerprint='contract')
        return tid

    def outcomes(self):
        return {r['task_id']: r for r in collect_outcomes(self.conn)}

    def all_consumers(self, tier=2):
        route = suggest_route(self.conn, project='p', tier=tier, min_parity_runs=0)
        ev = evaluate_harness_suite(self.conn, project='p', tier=tier, harnesses=['claude','codex'])
        cal = calibrate_routing(self.conn, project='p', tier=tier, min_runs=1)['recommendations']['p']
        return route, ev, cal

    def test_both_audit_probes_and_label_swap_have_no_empirical_winner(self):
        for i in range(5):
            self.task(f'bare-{i}')
            self.task(f'checked-{i}', lane='codex', rounds=2, verified=True)
        self.conn.execute('DELETE FROM critic_reviews')
        self.conn.execute("INSERT INTO task_routing (project,task_id,profile,updated_at) SELECT project,task_id,'standard',updated_at FROM tasks")
        for swap in (False, True):
            if swap:
                self.conn.execute("UPDATE tasks SET executor=CASE executor WHEN 'claude' THEN 'codex' ELSE 'claude' END")
            route, ev, cal = self.all_consumers()
            self.assertTrue(route.metrics['fallback'])
            self.assertFalse(route.metrics['escalated'])
            self.assertEqual(route.metrics['escalation_samples'], 0)
            self.assertIn('fallback', route.reason)
            self.assertIsNone(route.metrics['winner'])
            self.assertIsNone(ev['winner'])
            self.assertIsNone(cal['recommended_executor'])
            self.assertEqual(cal['status'], 'insufficient_data')
            for lane in ('claude', 'codex'):
                self.assertEqual(route.metrics[lane]['pending_count'], 5)
                self.assertIsNone(route.metrics[lane]['success_rate'])
                self.assertEqual(route.metrics[lane]['ucb_bonus'], 0)
            for row in ev['scorecard'] + cal['scores']:
                self.assertEqual(row['verified_passes'], 0)
                self.assertEqual(row['pending_count'], 5)
                self.assertIsNone(row['pass_rate'])
                self.assertIsNone(row['first_pass_rate'])

    def test_tier_three_failed_lane_does_not_beat_untried_prior(self):
        for i in range(5):
            self.task(f'failed-{i}', tier=3, state='failed')
            self.task(f'pending-{i}', tier=3, lane='codex')
        for has_pending in (True, False):
            if not has_pending:
                self.conn.execute("DELETE FROM tasks WHERE executor='codex'")
            for floor in (0, 5):
                with self.subTest(pending=has_pending, min_parity_runs=floor):
                    route = suggest_route(self.conn, tier=3, min_parity_runs=floor)
                    self.assertEqual(route.recommended, 'codex')
                    self.assertTrue(route.metrics['fallback'])
                    self.assertIsNone(route.metrics['winner'])
                    self.assertIn('Fallback: no resolved evidence for codex', route.reason)
                    self.assertEqual(route.metrics['claude']['success_rate'], 0.0)
                    self.assertIsNone(route.metrics['codex']['success_rate'])
                    self.assertIsNone(route.metrics['codex']['empirical_score'])
                    self.assertEqual(route.metrics['codex']['ucb_bonus'], 0.0)
                    self.assertEqual(route.metrics['codex']['pending_count'], 5 if has_pending else 0)

    def test_independent_round_one_round_two_and_tier_one(self):
        self.task('first', rounds=1, verified=True)
        self.task('second', rounds=2, verified=True)
        self.task('small', tier=1, verified=True)
        rows = self.outcomes()
        for tid, grade in (('first', True), ('second', False), ('small', None)):
            self.assertEqual(rows[tid]['disposition'], 'verified_pass')
            self.assertIs(rows[tid]['first_round_approval'], grade)
        route, ev, cal = self.all_consumers()
        self.assertEqual(route.metrics['claude']['verified_passes'], 2)
        self.assertEqual(ev['scorecard'][0]['first_pass_rate'], 0.5)
        self.assertEqual(cal['scores'][0]['first_pass_rate'], 0.5)
        _, ev1, _ = self.all_consumers(tier=1)
        self.assertIsNone(ev1['scorecard'][0]['first_pass_rate'])

    def waiver(self, tid, **overrides):
        values = dict(project='p', task_id=tid, attempt_id=1, head_sha='head',
                      contract_fingerprint='contract', actor='human', reason='approved exception',
                      accepted_at=NOW, expires_at='2999-01-01T00:00:00Z')
        values.update(overrides)
        cols = ','.join(values)
        self.conn.execute(f"INSERT INTO waivers ({cols}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))

    def test_waiver_is_assisted_and_never_independent(self):
        self.task('waived', verified=True)
        self.conn.execute('DELETE FROM critic_reviews')
        self.waiver('waived')
        self.assertEqual(self.outcomes()['waived']['disposition'], 'assisted_waiver')
        route, ev, cal = self.all_consumers()
        for row in (route.metrics['claude'], ev['scorecard'][0], cal['scores'][0]):
            self.assertEqual((row['assisted_count'], row['resolved_count']), (1, 0))
            self.assertIsNone(row['first_pass_rate'])
        self.assertIsNone(ev['winner'])

    def test_failures_pending_coverage_parity_and_ucb_invariance(self):
        for tid in ('pass1','pass2'):
            self.task(tid, rounds=1, verified=True)
        self.task('failed', state='failed')
        for tid in ('pending1','pending2'):
            self.task(tid)
        self.conn.execute("INSERT INTO task_routing (project,task_id,profile,updated_at) SELECT project,task_id,'standard',updated_at FROM tasks")
        before = suggest_route(self.conn, project='p', profile='standard', config=OcxConfig(routing_min_bucket_samples=3), min_parity_runs=1)
        route, ev, cal = self.all_consumers()
        keys = ('verified_passes','failures','pending_count','unknown_count','assisted_count','resolved_count','coverage')
        expected = (2,1,2,0,0,3,3/5)
        for row in (route.metrics['claude'], ev['scorecard'][0], cal['scores'][0]):
            self.assertEqual(tuple(row[k] for k in keys), expected)
        self.assertAlmostEqual(route.metrics['claude']['success_rate'], 2/3)
        for i in range(10):
            self.task(f'extra-{i}', state='running')
        self.conn.execute("INSERT OR IGNORE INTO task_routing (project,task_id,profile,updated_at) SELECT project,task_id,'standard',updated_at FROM tasks")
        after = suggest_route(self.conn, project='p', profile='standard', config=OcxConfig(routing_min_bucket_samples=3), min_parity_runs=1)
        for field in ('n_runs','success_rate','ucb_bonus','score'):
            self.assertEqual(before.metrics['claude'][field], after.metrics['claude'][field])
        self.assertEqual(before.metrics['escalation_samples'], after.metrics['escalation_samples'])
        self.assertEqual(before.metrics['escalated'], after.metrics['escalated'])
        self.assertEqual(after.metrics['claude']['pending_count'],12)
        self.assertEqual(after.metrics['claude']['coverage'],3/15)

    def test_three_consumer_parity_including_unknown_and_assisted(self):
        for lane in ('claude', 'codex'):
            for index in (1, 2):
                self.task(f'{lane}-pass{index}', lane=lane, rounds=index, verified=True)
                self.task(f'{lane}-pending{index}', lane=lane)
            self.task(f'{lane}-failed', lane=lane, state='failed')
            self.task(f'{lane}-legacy', lane=lane, state='archived')
            tid = self.task(f'{lane}-waived', lane=lane, verified=True)
            self.conn.execute('DELETE FROM critic_reviews WHERE task_id=?', (tid,))
            self.waiver(tid)
        route, ev, cal = self.all_consumers()
        by_eval = {r['harness']: r for r in ev['scorecard']}
        by_cal = {r['harness']: r for r in cal['scores']}
        keys = ('verified_passes','failures','pending_count','unknown_count','assisted_count','resolved_count','coverage')
        for lane in ('claude', 'codex'):
            for row in (route.metrics[lane], by_eval[lane], by_cal[lane]):
                self.assertEqual(tuple(row[k] for k in keys), (2,1,2,1,1,3,3/7))

    def test_read_only_ledger_and_attempt_cut_fence(self):
        self.task('reused', verified=True)
        for timestamp in (NOW, '2026-12-02T12:00:00Z'):
            self.conn.execute("INSERT INTO task_events(project,task_id,to_state,source,created_at) VALUES ('p','reused','queued','cut',?)", (timestamp,))
        self.conn.commit()
        allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
        self.conn.set_authorizer(lambda action, *args: sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY)
        self.addCleanup(self.conn.set_authorizer, None)
        rows = collect_outcomes(self.conn)
        self.assertEqual(rows[0]['disposition'], 'pending_unverified')
        self.assertEqual(summarize_outcomes(rows)['resolved_count'], 0)

    def test_round_one_requires_no_prior_rejection_and_errors_do_not_grade(self):
        self.task('reset', rounds=2, verified=True)
        self.conn.execute("UPDATE critic_reviews SET round_num=1 WHERE verdict='approve'")
        self.assertIs(self.outcomes()['reset']['first_round_approval'], False)
        self.conn.execute("UPDATE critic_reviews SET superseded=1 WHERE task_id='reset' AND verdict='changes_requested'")
        self.assertIs(self.outcomes()['reset']['first_round_approval'], False)
        self.task('retry', rounds=2, verified=True)
        self.conn.execute("UPDATE tasks SET attempt_id=2 WHERE task_id='retry'")
        seed_verified(self.conn, 'p', 'retry', fingerprint='contract')
        self.assertIs(self.outcomes()['retry']['first_round_approval'], True)
        self.task('error', verified=True)
        self.conn.execute("UPDATE critic_reviews SET verdict='error' WHERE task_id='error'")
        row = self.outcomes()['error']
        self.assertEqual(row['disposition'], 'pending_unverified')
        self.assertIsNone(row['first_round_approval'])

    def test_stale_relaxed_unpublished_and_wrong_attempt_results_never_pass(self):
        cases = {
            'superseded': ("UPDATE verifications SET superseded=1 WHERE task_id=?",),
            'review_superseded': ("UPDATE critic_reviews SET superseded=1 WHERE task_id=?",),
            'fingerprint': ("UPDATE critic_reviews SET contract_fingerprint='other' WHERE task_id=?",),
            'attempt': ("UPDATE tasks SET attempt_id=2 WHERE task_id=?",),
            'relaxed': ("UPDATE verifications SET strict_checks=0 WHERE task_id=?",),
            'flags': ("UPDATE verifications SET relaxed_flags_json='{\"allow_dirty\":true}' WHERE task_id=?",),
            'pending': ("UPDATE verifications SET pending=1 WHERE task_id=?",),
            'failed_receipt': ("UPDATE verifications SET pending=2 WHERE task_id=?",),
            'review_pending': ("UPDATE critic_reviews SET pending=1 WHERE task_id=?",),
            'same_vendor': ("UPDATE critic_reviews SET reviewer='claude' WHERE task_id=?",),
        }
        for tid, sqls in cases.items():
            self.task(tid, verified=True)
            for sql in sqls:
                self.conn.execute(sql, (tid,))
        self.task('unknown', state='archived')
        self.task('expired', verified=True)
        self.conn.execute("DELETE FROM critic_reviews WHERE task_id='expired'")
        self.waiver('expired', expires_at='2020-01-01T00:00:00Z')
        before = self.conn.total_changes
        rows = collect_outcomes(self.conn)
        self.assertEqual(rows, collect_outcomes(self.conn))
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(summarize_outcomes(rows)['verified_passes'], 0)
        self.assertEqual(self.outcomes()['unknown']['disposition'],'unknown_legacy')

    def test_later_failure_rejection_and_pending_override_old_approval(self):
        for tid in ('failed','rejected','unpublished'):
            self.task(tid, rounds=1, verified=True)
            seed_verified(self.conn,'p',tid,fingerprint='contract')
        self.conn.execute("UPDATE verifications SET passed=0 WHERE verification_id=(SELECT MAX(verification_id) FROM verifications WHERE task_id='failed')")
        self.conn.execute("UPDATE critic_reviews SET verdict='changes_requested' WHERE review_id=(SELECT MAX(review_id) FROM critic_reviews WHERE task_id='rejected')")
        self.conn.execute("UPDATE critic_reviews SET pending=1 WHERE review_id=(SELECT MAX(review_id) FROM critic_reviews WHERE task_id='unpublished')")
        self.assertEqual(summarize_outcomes(collect_outcomes(self.conn))['verified_passes'],0)
        self.assertEqual(self.outcomes()['failed']['disposition'],'terminal_failure')
        self.assertIs(self.outcomes()['failed']['first_round_approval'], False)
        self.assertEqual(self.outcomes()['rejected']['disposition'],'pending_unverified')

    def test_accepted_event_and_paired_expiry_or_supersession(self):
        self.task('event', verified=True)
        self.conn.execute('DELETE FROM critic_reviews')
        detail = dict(head_sha='head', attempt_id=1, contract_fingerprint='contract', actor='human', reason='exception')
        self.conn.execute("INSERT INTO task_events (project,task_id,from_state,to_state,source,reason,created_at) VALUES ('p','event','ready_to_merge','ready_to_merge','accepted',?,?)", (json.dumps(detail), NOW))
        event_id = self.conn.execute('SELECT MAX(event_id) FROM task_events').fetchone()[0]
        self.assertEqual(self.outcomes()['event']['disposition'],'assisted_waiver')
        self.waiver('event', event_id=event_id, superseded=1)
        self.assertEqual(self.outcomes()['event']['disposition'],'pending_unverified')
        self.conn.execute('UPDATE waivers SET superseded=0,pending=1')
        self.assertEqual(self.outcomes()['event']['disposition'],'pending_unverified')
        self.conn.execute("UPDATE waivers SET pending=0,expires_at='2026-12-02T12:00:00Z'")
        clock = datetime(2026,12,2,12,tzinfo=timezone.utc)
        self.assertEqual(collect_outcomes(self.conn, now=clock)[0]['disposition'],'pending_unverified')

    def test_archived_rework_cannot_reuse_pre_rework_approval(self):
        for origin in ('running', 'held', 'needs_you'):
            tid = self.task(origin, verified=True)
            self.conn.execute("UPDATE tasks SET state='archived' WHERE task_id=?", (tid,))
            self.conn.executemany("INSERT INTO task_events(project,task_id,from_state,to_state,source,created_at) VALUES ('p',?,?,?,'dismiss',?)",
                [(tid, 'ready_to_merge', origin, NOW), (tid, origin, 'archived', NOW)])
        route, ev, cal = self.all_consumers()
        for row in (route.metrics['claude'], ev['scorecard'][0], cal['scores'][0]):
            self.assertEqual((row['verified_passes'],row['pending_count'],row['resolved_count']), (0,3,0))
            self.assertEqual(row['coverage'], 0.0)
        self.assertIsNone(ev['winner'])
        self.assertIsNone(cal['recommended_executor'])

    def test_archived_attempt_without_current_evidence_is_unknown(self):
        self.task('recut', state='archived', verified=True)
        self.conn.execute('UPDATE tasks SET attempt_id=2')
        route, ev, cal = self.all_consumers()
        for row in (route.metrics['claude'], ev['scorecard'][0], cal['scores'][0]):
            self.assertEqual((row['unknown_count'],row['pending_count'],row['verified_passes']), (1,0,0))

    def test_archived_failure_and_all_active_states_are_visible(self):
        self.task('failed', state='archived')
        self.conn.execute("INSERT INTO task_events(project,task_id,from_state,to_state,source,created_at) VALUES ('p','failed','failed','archived','dismiss',?)", (NOW,))
        for state in ('queued','running','verifying','reviewing','needs_you','held'):
            self.task(state, state=state)
        route, ev, cal = self.all_consumers()
        for row in (route.metrics['claude'],ev['scorecard'][0],cal['scores'][0]):
            self.assertEqual((row['failures'],row['pending_count']),(1,6))

    def test_missing_and_legacy_tables_never_create_success(self):
        bare = sqlite3.connect(':memory:')
        self.addCleanup(bare.close)
        self.assertEqual(collect_outcomes(bare),[])
        bare.executescript("""
            CREATE TABLE tasks(project TEXT,task_id TEXT,state TEXT,tier INTEGER,executor TEXT);
            CREATE TABLE verifications(verification_id INTEGER,project TEXT,task_id TEXT,
                head_sha TEXT,passed INTEGER,strict_checks INTEGER);
            CREATE TABLE critic_reviews(review_id INTEGER,project TEXT,task_id TEXT,
                head_sha TEXT,verdict TEXT,round_num INTEGER,reviewer TEXT);
            INSERT INTO tasks VALUES('p','old','ready_to_merge',2,'claude');
            INSERT INTO verifications VALUES(1,'p','old','head',1,1);
            INSERT INTO critic_reviews VALUES(1,'p','old','head','approve',1,'codex');
        """)
        self.assertEqual(collect_outcomes(bare)[0]['disposition'], 'verified_pass')
        self.task('legacy', state='archived', verified=True)
        self.conn.execute('UPDATE verifications SET strict_checks=NULL')
        self.assertNotEqual(self.outcomes()['legacy']['disposition'],'verified_pass')
        self.conn.execute('UPDATE verifications SET strict_checks=1,contract_fingerprint=NULL')
        self.conn.execute('UPDATE critic_reviews SET contract_fingerprint=NULL')
        self.assertEqual(self.outcomes()['legacy']['disposition'],'verified_pass')
        self.conn.row_factory=sqlite3.Row
        self.assertEqual(self.outcomes()['legacy']['disposition'],'verified_pass')


if __name__ == '__main__':
    unittest.main()
