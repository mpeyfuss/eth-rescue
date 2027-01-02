; Compiled by packaging/build.py. Installs for the current user, without admin.
#define Name "ETH Rescue"

[Setup]
; Never change AppId: updates find the installed copy by it.
AppId={{6F0C7C52-6B0B-4B7E-9C57-0E4B7C1D9A35}
AppName={#Name}
AppVersion={#Version}
AppPublisherURL=https://github.com/mpeyfuss/eth-rescue
DefaultDirName={localappdata}\Programs\{#Name}
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=force
RestartApplications=no
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\{#Name}.exe
WizardStyle=modern
OutputDir={#Out}
OutputBaseFilename={#OutName}

[InstallDelete]
; Files of the old version that the new one no longer has.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#Dist}\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{autoprograms}\{#Name}"; Filename: "{app}\{#Name}.exe"

[Run]
Filename: "{app}\{#Name}.exe"; Description: "Open {#Name}"; Flags: nowait postinstall skipifsilent
; The app passes /RELAUNCH=1 when it updates itself.
Filename: "{app}\{#Name}.exe"; Flags: nowait; Check: Relaunch

[Code]
function Relaunch: Boolean;
begin
  Result := ExpandConstant('{param:relaunch|0}') = '1';
end;
