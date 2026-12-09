; NSIS installer hooks (tauri.windows.conf.json → bundle.windows.nsis.installerHooks).
;
; An update installs over the previous version and only overwrites the files
; it ships, so a library the new backend no longer bundles stays behind in
; sfs-backend\_internal. PyInstaller keeps Python code inside the executable
; and only compiled files (.pyd) in those folders, so a leftover folder is an
; empty namespace package that shadows the real library: after 2.2 → 2.3,
; 2.2's zstandard folder made httpx ask for zstd and then fail to decode it,
; and the Plugins catalog could not be read. Remove the old backend first;
; the new one is copied in whole. User data lives in %APPDATA%, not here.
!macro NSIS_HOOK_PREINSTALL
  ${If} ${FileExists} "$INSTDIR\sfs-backend\sfs-backend.exe"
    DetailPrint "Removing the previous backend"
    RMDir /r "$INSTDIR\sfs-backend"
  ${EndIf}
!macroend
