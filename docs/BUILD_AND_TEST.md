# Build, test and install CommitMaster

Run every command in PowerShell from the project folder. You need Python 3.10 or newer, Git for
Windows, and, for the Store package only, the Windows 10/11 SDK.

## 1. Set up once

```powershell
python -m pip install -r requirements.txt pyinstaller
```

## 2. Try it from the source code

```powershell
python app.py
```

It must open at the sign-in screen (the first run shows a short setup window before it).

To try it with an empty profile, without touching your real accounts:

```powershell
$env:COMMITMASTER_DATA_DIR = "$env:TEMP\cm-test"; python app.py; Remove-Item Env:COMMITMASTER_DATA_DIR
```

## 3. Run the tests

```powershell
Get-ChildItem tests -Filter "test_*.py" | ForEach-Object { python -m unittest "tests.$($_.BaseName)"; if ($LASTEXITCODE) { Write-Host "FAILED: $($_.Name)" -ForegroundColor Red } }
```

Each file runs on its own. The tests use temporary folders and pretend remotes: they never push to
GitHub and never open your accounts. If one fails with a "tcl_findLibrary" or "init.tcl" message,
run that file again; it is a known fault of the Windows Tk toolkit when many windows open quickly.

## 4. Build

Raise `version` in `store_identity.json` first (for example 3.1.0.0 to 3.1.1.0; the last number
must stay 0). Close CommitMaster. Then double-click `Build_All_Packages.bat`, or run:

```powershell
python build_exe.py
```

```powershell
python build_msix.py --test-sign
```

| File in `dist` | What it is for |
| --- | --- |
| `CommitMaster-User.exe` | The portable program. Runs without installing. |
| `CommitMaster.zip` | The same program with a short README, to give to someone. |
| `CommitMaster.msix` | Unsigned package to upload to Microsoft Partner Center. It cannot be installed directly. |
| `CommitMaster-test.msix` | The same package, signed for testing on your own PC. |
| `CommitMaster-TestCert.cer` | The certificate for that test copy. Do not give it to users. |

The build stops if a database, session file, key, avatar, config file, the server or the admin
terminal is inside the program.

## 5. Check the program

1. Double-click `dist\CommitMaster-User.exe`. It must stop at the sign-in screen, not in an account
   you did not choose. If you stayed signed in as a normal user, it opens that account.
2. Open Git Desktop in the app, choose a repository with changes, and commit.
3. For a large test, this makes a throw-away repository with 1,200 new files:

```powershell
$r = "$env:TEMP\cm-big"; New-Item -ItemType Directory $r | Out-Null; git -C $r init; 1..1200 | ForEach-Object { Set-Content "$r\file_$_.txt" "line $_" }
```

Add that folder in the app and commit everything, either as one commit or as one commit per file.

### If Windows blocks the program

Smart App Control and SmartScreen judge unsigned programs by reputation, and every new build is a new
unknown file. Windows can therefore block a build of the EXE, and possibly the test package, even when
nothing is wrong with it. The first start of a new build can also take up to a minute. Do not turn
Smart App Control off for this. The Microsoft Store version is signed by Microsoft and is the right
one to give to people. To try a package before everyone gets it, use a package flight in Partner Center.

## 6. Install the test package on your PC

The Microsoft Store version of CommitMaster has the same identity, so Windows does not keep both.
Uninstall the Store version first (Settings, Apps, CommitMaster, Uninstall). Uninstalling removes
data that Windows stored privately for the package. Copy `%LOCALAPPDATA%\CommitMaster` somewhere
safe before you do this.

1. Right-click `Install_Certificate.bat` and choose Run as administrator. This makes Windows accept
   app packages signed with your test certificate.
2. Double-click `dist\CommitMaster-test.msix` and choose Install.
3. Start CommitMaster from the Start menu. It must open at the sign-in screen.
4. When you are done, stop trusting the certificate from an administrator PowerShell:

```powershell
.\Install_Certificate.bat remove
```

## 7. Publish

Upload `dist\CommitMaster.msix` to your existing app in Partner Center. Microsoft signs it. Its
version must be higher than the one in the Store.

## 8. The admin terminal

Administration is a separate program with its own username and password. It is not in the EXE or MSIX.

```powershell
python admin_terminal.py
```

The first run asks you to choose the admin username and password. Type `help` to see the commands.
For a cloud server, use `python admin_terminal.py --server https://your-server`; the server asks for
its administrator password and authenticator code. If you forget the local admin password, delete
`admin_terminal.json` in `%LOCALAPPDATA%\CommitMaster` and run it again.

The local admin password keeps the terminal from being used casually. It cannot protect the data from
someone who is already signed in to Windows as you, because that person can read the files directly.
