; Inno Setup script. Compile with: iscc installer\windows\itvr-backups.iss
; Per-user install, so the data folder next to the exe stays writable without admin rights.
#define AppVer GetEnv("ITVR_VERSION")
#if AppVer == ""
  #define AppVer "0.0.0"
#endif

[Setup]
AppName=ITVR Backups
AppVersion={#AppVer}
AppPublisher=ITVR Technology
DefaultDirName={localappdata}\Programs\ITVR Backups
DefaultGroupName=ITVR Backups
PrivilegesRequired=lowest
OutputDir=..\..\dist
OutputBaseFilename=ITVR-Backups-Setup-{#AppVer}
Compression=lzma2
SolidCompression=yes
UninstallDisplayName=ITVR Backups

[Files]
Source: "..\..\dist\itvr-backups.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\ITVR Backups"; Filename: "{app}\itvr-backups.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\ITVR Backups"; Filename: "{app}\itvr-backups.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Run]
Filename: "{app}\itvr-backups.exe"; Description: "Start ITVR Backups"; Flags: nowait postinstall skipifsilent
