class Pitloop < Formula
  include Language::Python::Virtualenv

  desc "Zero-dependency local control plane for multi-harness coding agents"
  homepage "https://github.com/Endlesscrazz/pitloop"
  url "https://github.com/Endlesscrazz/pitloop/archive/refs/tags/v1.2.0.tar.gz"
  sha256 "2474710d2e263bf875a7a5b7bc0b8eefbbed36909c4d5e64d86d0b2342ccc519"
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
