Unicode true
Name "Кадр"
OutFile "build-output\Kadr-Test-1.16.21-x64.exe"
InstallDir "$LOCALAPPDATA\Programs\Kadr"
InstallDirRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Kadr" "InstallLocation"
RequestExecutionLevel user
SilentInstall silent
SetCompressor /SOLID zlib
Icon "kadr.ico"
UninstallIcon "kadr.ico"

!include "LogicLib.nsh"
!include "FileFunc.nsh"
LoadLanguageFile "${NSISDIR}\Contrib\Language files\Russian.nlf"

Function .onInit
    ${GetParameters} $0
    ClearErrors
    ${GetOptions} $0 "/NOLAUNCH" $1
    IfErrors done
    StrCpy $R9 "skip"
done:
FunctionEnd

Section
    SetShellVarContext current
    SetOverwrite on
    AllowSkipFiles off
    SetOutPath "$INSTDIR"
    File "build-output\Kadr.exe"
    File "Инструкция.txt"
    SetOutPath "$INSTDIR\engine"
    File "engine\ffmpeg.exe"
    File "engine\ffprobe.exe"
    File "engine\LICENSE"
    File "engine\README.txt"
    File "engine\yt-dlp.exe"
    File "engine\deno.exe"
    File "engine\LICENSE-yt-dlp.txt"
    File "engine\LICENSE-deno.txt"
    File "engine\Загрузчик.txt"
    SetOutPath "$INSTDIR"
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Kadr" "DisplayName" "Кадр"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Kadr" "DisplayVersion" "1.16.21"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Kadr" "DisplayIcon" "$INSTDIR\Kadr.exe"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Kadr" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Kadr" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
    WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Kadr" "NoModify" 1
    WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Kadr" "NoRepair" 1
    CreateShortcut "$SMPROGRAMS\Кадр.lnk" "$INSTDIR\Kadr.exe"
    CreateShortcut "$DESKTOP\Кадр.lnk" "$INSTDIR\Kadr.exe"
    IfFileExists "$LOCALAPPDATA\KadrNext\duration.txt" migration_done
    IfFileExists "$LOCALAPPDATA\Kadr\duration.txt" 0 migration_done
    CreateDirectory "$LOCALAPPDATA\KadrNext"
    CopyFiles /SILENT "$LOCALAPPDATA\Kadr\duration.txt" "$LOCALAPPDATA\KadrNext"
migration_done:
    ${If} $R9 != "skip"
        Exec '"$INSTDIR\Kadr.exe"'
    ${EndIf}
SectionEnd

Section "Uninstall"
    SetShellVarContext current
    Delete "$DESKTOP\Кадр.lnk"
    Delete "$SMPROGRAMS\Кадр.lnk"
    Delete "$INSTDIR\Kadr.exe"
    Delete "$INSTDIR\Инструкция.txt"
    Delete "$INSTDIR\engine\ffmpeg.exe"
    Delete "$INSTDIR\engine\ffprobe.exe"
    Delete "$INSTDIR\engine\LICENSE"
    Delete "$INSTDIR\engine\README.txt"
    Delete "$INSTDIR\engine\yt-dlp.exe"
    Delete "$INSTDIR\engine\deno.exe"
    Delete "$INSTDIR\engine\LICENSE-yt-dlp.txt"
    Delete "$INSTDIR\engine\LICENSE-deno.txt"
    Delete "$INSTDIR\engine\Загрузчик.txt"
    RMDir "$INSTDIR\engine"
    Delete "$INSTDIR\Uninstall.exe"
    RMDir "$INSTDIR"
    DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Kadr"
SectionEnd

