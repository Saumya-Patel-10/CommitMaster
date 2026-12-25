"""Build the Microsoft Store package. Nothing is uploaded or installed.

    python build_msix.py                dist/CommitMaster.msix, unsigned, to upload to Partner Center
    python build_msix.py --test-sign    also dist/CommitMaster-test.msix, to install on this PC

The Store signs the uploaded package itself. The test copy is signed with a self-signed
certificate from your personal certificate store. It only installs after you trust that certificate
once with Install_Certificate.bat. The app is always compiled fresh, so an old .exe is never packaged.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
from xml.sax.saxutils import quoteattr, escape

from build_exe import APP_DIR, DIST_DIR, WORK_DIR, build_single, check_contents, remove_tree

LAYOUT_DIR = os.path.join(WORK_DIR, "msix_layout")
OUTPUT_MSIX = os.path.join(DIST_DIR, "CommitMaster.msix")
TEST_MSIX = os.path.join(DIST_DIR, "CommitMaster-test.msix")
TEST_CERT = os.path.join(DIST_DIR, "CommitMaster-TestCert.cer")
SUMMARY = "Review your changes, write clear commit messages, and commit and push safely."

MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<Package
  xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
  xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10"
  xmlns:rescap="http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities"
  IgnorableNamespaces="uap rescap">
  <Identity Name={name} Publisher={publisher} Version={version} ProcessorArchitecture="x64" />
  <Properties>
    <DisplayName>{display}</DisplayName>
    <PublisherDisplayName>{publisher_display}</PublisherDisplayName>
    <Logo>Assets\\StoreLogo.png</Logo>
    <Description>{summary}</Description>
  </Properties>
  <Dependencies>
    <TargetDeviceFamily Name="Windows.Desktop" MinVersion="10.0.17763.0" MaxVersionTested="10.0.26100.0" />
  </Dependencies>
  <Resources><Resource Language="en-us" /></Resources>
  <Applications>
    <Application Id="App" Executable={executable} EntryPoint="Windows.FullTrustApplication">
      <uap:VisualElements DisplayName={display_attr} Description={summary_attr} BackgroundColor="#0d1117"
        Square150x150Logo="Assets\\Square150x150Logo.png" Square44x44Logo="Assets\\Square44x44Logo.png">
        <uap:DefaultTile Wide310x150Logo="Assets\\Wide310x150Logo.png" />
        <uap:SplashScreen Image="Assets\\SplashScreen.png" BackgroundColor="#0d1117" />
      </uap:VisualElements>
    </Application>
  </Applications>
  <Capabilities><rescap:Capability Name="runFullTrust" /></Capabilities>
</Package>
"""


def load_store_identity() -> dict:
    with open(os.path.join(APP_DIR, "store_identity.json"), encoding="utf-8") as handle:
        identity = json.load(handle)
    if not re.fullmatch(r"\d+\.\d+\.\d+\.0", identity["version"]):
        raise SystemExit("[ERROR] The version in store_identity.json must look like 3.1.0.0 (the Store needs a final 0).")
    return identity


def find_windows_kit_tool(tool_name: str) -> str:
    """makeappx.exe or signtool.exe from the newest installed Windows SDK."""
    found = [p for root in (r"C:\Program Files (x86)", r"C:\Program Files")
             for p in glob.glob(rf"{root}\Windows Kits\10\bin\*\x64\{tool_name}")]
    if not found:
        raise SystemExit(f"[ERROR] {tool_name} was not found. Install the Windows SDK "
                         "(https://developer.microsoft.com/windows/downloads/windows-sdk/) and run this again.")
    return max(found, key=lambda p: [int(n) for n in re.findall(r"\d+", p.split("bin")[1])[:4]])


def write_assets(folder: str) -> None:
    from PIL import Image
    os.makedirs(folder, exist_ok=True)
    icon = Image.open(os.path.join(APP_DIR, "icon_user.ico")).convert("RGBA")
    for name, (w, h) in {"Square150x150Logo.png": (150, 150), "Square44x44Logo.png": (44, 44),
                         "StoreLogo.png": (50, 50), "Wide310x150Logo.png": (310, 150),
                         "SplashScreen.png": (620, 300)}.items():
        side = int(min(w, h) * 0.72)
        canvas = Image.new("RGBA", (w, h), (13, 17, 23, 255))
        scaled = icon.resize((side, side), Image.Resampling.LANCZOS)
        canvas.paste(scaled, ((w - side) // 2, (h - side) // 2), scaled)
        canvas.save(os.path.join(folder, name), "PNG")


def write_layout(program_dir: str, identity: dict) -> None:
    """A clean folder each time, so nothing from an earlier build can end up in the package."""
    remove_tree(LAYOUT_DIR)
    shutil.copytree(program_dir, LAYOUT_DIR)
    write_assets(os.path.join(LAYOUT_DIR, "Assets"))
    with open(os.path.join(LAYOUT_DIR, "AppxManifest.xml"), "w", encoding="utf-8") as handle:
        handle.write(MANIFEST.format(
            name=quoteattr(identity["package_name"]), publisher=quoteattr(identity["publisher_name"]),
            version=quoteattr(identity["version"]), executable=quoteattr(identity["executable"]),
            display=escape(identity["package_display_name"]), display_attr=quoteattr(identity["package_display_name"]),
            publisher_display=escape(identity["publisher_display_name"]),
            summary=escape(SUMMARY), summary_attr=quoteattr(SUMMARY)))
    check_contents(os.path.relpath(os.path.join(base, f), LAYOUT_DIR)
                   for base, _dirs, files in os.walk(LAYOUT_DIR) for f in files)


def test_certificate(publisher: str) -> str:
    """Thumbprint of the personal self-signed test certificate, made once and then reused.

    The private key stays in the Windows certificate store. No .pfx file or password is written.
    """
    script = (
        "$ErrorActionPreference='Stop'; $s=$env:CM_SUBJECT;"
        "$c=Get-ChildItem Cert:\\CurrentUser\\My -CodeSigningCert | Where-Object { $_.Subject -eq $s -and "
        "$_.NotAfter -gt (Get-Date).AddDays(30) } | Sort-Object NotAfter -Descending | Select-Object -First 1;"
        "if(-not $c){$c=New-SelfSignedCertificate -Type Custom -Subject $s -KeyUsage DigitalSignature "
        "-KeyExportPolicy NonExportable -FriendlyName 'CommitMaster test certificate' "
        "-CertStoreLocation 'Cert:\\CurrentUser\\My' "
        "-TextExtension @('2.5.29.37={text}1.3.6.1.5.5.7.3.3','2.5.29.19={text}')};"
        "Export-Certificate -Cert $c -FilePath $env:CM_CER -Force | Out-Null; $c.Thumbprint")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", script], capture_output=True, text=True,
                            env={**os.environ, "CM_SUBJECT": publisher, "CM_CER": TEST_CERT})
    thumbprint = (result.stdout.split() or [""])[-1]
    if result.returncode or not re.fullmatch(r"[0-9A-F]{40}", thumbprint):
        raise SystemExit(f"[ERROR] The test certificate could not be prepared: {result.stderr.strip()}")
    return thumbprint


def main(test_sign: bool = False) -> None:
    identity = load_store_identity()
    makeappx = find_windows_kit_tool("makeappx.exe")
    program = build_single("app.py", os.path.splitext(identity["executable"])[0], folder_build=True)
    write_layout(os.path.dirname(program), identity)
    os.makedirs(DIST_DIR, exist_ok=True)
    result = subprocess.run([makeappx, "pack", "/d", LAYOUT_DIR, "/p", OUTPUT_MSIX, "/o"], capture_output=True, text=True)
    if result.returncode:
        raise SystemExit("[ERROR] The package could not be made:\n" + (result.stdout + result.stderr)[-1500:])
    print(f"[OK] {OUTPUT_MSIX} (version {identity['version']}, unsigned, for Partner Center)")
    if test_sign:
        shutil.copy2(OUTPUT_MSIX, TEST_MSIX)
        result = subprocess.run([find_windows_kit_tool("signtool.exe"), "sign", "/fd", "SHA256", "/sha1",
                                 test_certificate(identity["publisher_name"]), TEST_MSIX], capture_output=True, text=True)
        if result.returncode:
            os.remove(TEST_MSIX)
            raise SystemExit("[ERROR] The test copy could not be signed: " + (result.stderr or result.stdout).strip())
        print(f"[OK] {TEST_MSIX} (test copy; run Install_Certificate.bat once before installing it)")


if __name__ == "__main__":
    main(test_sign="--test-sign" in sys.argv[1:])
