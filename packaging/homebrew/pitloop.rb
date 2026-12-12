class Pitloop < Formula
  include Language::Python::Virtualenv

  desc "Zero-dependency local control plane for multi-harness coding agents"
  homepage "https://github.com/Endlesscrazz/pitloop"
  url "https://github.com/Endlesscrazz/pitloop/archive/refs/tags/v1.4.0.tar.gz"
  version "1.4.0"
  sha256 "c5157d42b05b09816ec6ba14d2522f53687def384f5e7f41fbd4bb3b1d8935af"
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
