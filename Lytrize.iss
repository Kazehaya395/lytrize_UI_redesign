; Lytrize Windows installer script for Inno Setup 6 / 7.
;
; Invoked by build_exe.ps1 -MakeInstaller (which reads version from
; pyproject.toml and passes /DAppVersion=x.y.z).
; Can also be run directly:  ISCC.exe "/DAppVersion=2.0.0" Lytrize.iss
;
; Expects the default folder build layout:  dist\Lytrize\{#AppName}.exe
; (i.e. build_exe.ps1 WITHOUT -OneFile, which produces dist\{#AppName}.exe
;  and is therefore not supported by this script).

#ifndef AppName
  #define AppName "Lytrize"
#endif
#define AppPublisher "Lytrize"
#ifndef AppVersion
  #define AppVersion "2.0.0"
#endif

; AppId is the identity used for upgrades and uninstall entries. NEVER change
; it between releases or Windows will see the new installer as a new product.
[Setup]
AppId={{9742252C-A0AA-4358-ACF0-A625AF307EC7}}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\{#AppName}
PrivilegesRequired=lowest
DefaultGroupName={#AppName}
UninstallDisplayIcon={app}\{#AppName}.exe
OutputDir=dist
OutputBaseFilename={#AppName}-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes
CloseApplications=yes

; Display the root MIT + NO CLAUDE (MITNC-1.0) LICENSE file contents during installation
#if FileExists("LICENSE")
LicenseFile=LICENSE
#endif

; Setup icon: only when the repo actually ships one (mirrors build_exe.ps1,
; which falls back to a default exe icon with a warning instead of failing).
#if FileExists("backend\assets\lytrize.ico")
SetupIconFile=backend\assets\lytrize.ico
#endif

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional icons:"; Flags: unchecked

[Files]
Source: "dist\{#AppName}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion
#if FileExists("LICENSE")
Source: "LICENSE"; DestDir: "{app}"; Flags: ignoreversion
#endif

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppName}.exe"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppName}.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppName}.exe"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent
