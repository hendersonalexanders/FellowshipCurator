; Inno Setup script for the Windows installer (Inno Setup 6: https://jrsoftware.org/isinfo.php).
; Build the PyInstaller bundle first, then from the repo root:
;   iscc /DAppVersion=0.1.0 packaging\installer.iss
; packaging\build.ps1 does both. Output: dist\FellowshipCurator-Setup-<version>.exe
;
; Installs per user (no administrator prompt) into %LOCALAPPDATA%\Programs. The user's
; events and settings live in %LOCALAPPDATA%\Fellowship Curator, outside the install
; folder, so upgrading or uninstalling never touches them. That includes downloaded LLM
; models (models\ there, several GB): use "Delete download" in the app's Model setup, or
; delete that folder by hand, to reclaim the space.

#define AppName "Fellowship Curator"
#define AppExe "Fellowship Curator.exe"
#ifndef AppVersion
  #define AppVersion "0.0.0-dev"
#endif

[Setup]
; Never change AppId: it is how Windows knows a new installer upgrades this app.
AppId={{590ACD77-40D1-4F8E-97AE-7B5B5BB2502A}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=Alex Henderson
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=FellowshipCurator-Setup-{#AppVersion}
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; Close a running copy before replacing its files during an upgrade.
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[InstallDelete]
; Clear the previous version's bundled libraries so stale files don't linger after upgrades.
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\engine"

[Files]
Source: "..\dist\{#AppName}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent
