class Pitloop < Formula
  include Language::Python::Virtualenv

  desc "Zero-dependency local control plane for multi-harness coding agents"
  homepage "https://github.com/Endlesscrazz/pitloop"
  url "https://github.com/Endlesscrazz/pitloop/archive/refs/tags/v1.0.0.tar.gz"
  sha256 "REPLACE_WITH_RELEASE_TARBALL_SHA256"
  license "MIT"

  depends_on "python@3.12"

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match "Pitloop", shell_output("#{bin}/pitloop --help")
    system "#{bin}/pitloop", "models", "--json"
  end
end
