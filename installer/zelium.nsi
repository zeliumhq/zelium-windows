; Copyright 2026 The zelium Authors
; Copyright 2025 The Helium Authors
; You can use, redistribute, and/or modify this source code under
; the terms of the GPL-3.0 license that can be found in the LICENSE file.
;
; NSIS installer script for Zelium, from helium-windows' installer/helium.nsi.
; Wraps setup.exe + the installer archive with a GUI.
;
; Required defines (passed via makensis -D, see zelium_windows/packaging.py):
;   VERSION         - Numeric version, Helium's (e.g., 0.23.0.1)
;   DISPLAY_VERSION - Version shown to the user (e.g., 0.23.0.1 (433c09e1))
;   ARCH            - Target architecture (x64 or arm64)
;   INSTALL_SUBDIR  - Install directory under %LOCALAPPDATA% / Program Files, as
;                     setup.exe makes it from chromium_install_modes.h (e.g., Zelium)
;   SETUP_EXE       - Path to setup.exe
;   ARCHIVE_7Z      - Path to the compressed installer archive (helium.packed.7z)
;   ICON_FILE       - Path to the .ico file
;   WIZARD_DIR      - Optional: the directory of zelium's side panel for the welcome and finish
;                     pages, zelium_wizard_<scale>.bmp (zelium's branding/gen.py); without it they
;                     show NSIS's own
;   OUTPUT_FILE     - Output installer .exe path
;   LICENSE_FILE    - Path to LICENSE file

!include "MUI2.nsh"
!include "x64.nsh"
!include "WinVer.nsh"
!include "nsDialogs.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"

; --- Product Information ---
!define PRODUCT_NAME "Zelium"
!define PRODUCT_PUBLISHER "The Zelium Authors"

; --- Installer Configuration ---
Name "${PRODUCT_NAME} ${DISPLAY_VERSION}"
OutFile "${OUTPUT_FILE}"
Unicode true
ManifestDPIAware true
SetCompress off
; Also omit the input timestamps of the wizard bitmaps embedded by MUI.
SetDateSave off
RequestExecutionLevel user
ShowInstDetails show

; --- Variables ---
Var InstallType
Var SetupExitCode
Var SetupFlags
Var InstallFailed
Var RadioUser
Var RadioSystem
Var SystemInstallExists

; --- MUI2 Configuration ---
!define MUI_ICON "${ICON_FILE}"
!ifdef WIZARD_DIR
  !define MUI_WELCOMEFINISHPAGE_BITMAP "${WIZARD_DIR}\zelium_wizard_100.bmp"
  !define MUI_CUSTOMFUNCTION_GUIINIT ZeliumGUIInit
!endif
!define MUI_ABORTWARNING
!define MUI_ABORTWARNING_TEXT "Are you sure you want to cancel ${PRODUCT_NAME} installation?"

; Welcome page
!define MUI_WELCOMEPAGE_TITLE "Welcome to ${PRODUCT_NAME} Setup"
!define MUI_WELCOMEPAGE_TEXT "Setup will install ${PRODUCT_NAME} ${DISPLAY_VERSION} on your computer.$\r$\n$\r$\nClick Next to continue."
!insertmacro MUI_PAGE_WELCOME

; License page
!insertmacro MUI_PAGE_LICENSE "${LICENSE_FILE}"

; Install type selection (custom page)
Page custom InstallTypePage InstallTypePageLeave

; Installation progress
!insertmacro MUI_PAGE_INSTFILES

; Finish page
!define MUI_FINISHPAGE_TITLE "${PRODUCT_NAME} has been installed"
!define MUI_FINISHPAGE_TEXT "${PRODUCT_NAME} has been successfully installed on your computer.$\r$\n$\r$\nClick Finish to close Setup."
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_TEXT "Launch ${PRODUCT_NAME}"
!define MUI_FINISHPAGE_RUN_FUNCTION LaunchZelium
!insertmacro MUI_PAGE_FINISH

; --- Language ---
!insertmacro MUI_LANGUAGE "English"

; --- Version Information ---
VIProductVersion "${VERSION}"
VIAddVersionKey "ProductName" "${PRODUCT_NAME}"
VIAddVersionKey "CompanyName" "${PRODUCT_PUBLISHER}"
VIAddVersionKey "FileDescription" "${PRODUCT_NAME} Installer"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "ProductVersion" "${DISPLAY_VERSION}"
VIAddVersionKey "LegalCopyright" "Copyright The Zelium Authors"

; =============================================================================
; Custom Install Type Page
; =============================================================================

Function InstallTypePage
  !insertmacro MUI_HEADER_TEXT "Installation Type" "Choose how you want to install ${PRODUCT_NAME}."

  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == error
    Abort
  ${EndIf}

  ${NSD_CreateLabel} 0 0 100% 24u "Select the installation type:"
  Pop $0

  ${NSD_CreateRadioButton} 10u 30u 280u 12u "Install for current user only (recommended)"
  Pop $RadioUser

  ${NSD_CreateLabel} 24u 44u 280u 16u "Installs to your user profile. No administrator privileges required."
  Pop $0

  ${NSD_CreateRadioButton} 10u 66u 280u 12u "Install for all users"
  Pop $RadioSystem

  ${NSD_CreateLabel} 24u 80u 280u 16u "Installs system-wide. Requires administrator privileges."
  Pop $0

  ${If} $SystemInstallExists == "1"
    ; Disable per-user option and force system install when a system-wide installation already exists
    EnableWindow $RadioUser 0
    ${NSD_SetState} $RadioSystem ${BST_CHECKED}
    ${NSD_CreateLabel} 10u 104u 300u 16u "A system-wide installation was detected. Per-user installation is unavailable."
    Pop $0
  ${Else}
    ${If} $InstallType == "system"
      ${NSD_SetState} $RadioSystem ${BST_CHECKED}
    ${Else}
      ${NSD_SetState} $RadioUser ${BST_CHECKED}
    ${EndIf}
  ${EndIf}

  nsDialogs::Show
FunctionEnd

Function InstallTypePageLeave
  ${NSD_GetState} $RadioUser $0
  ${If} $0 == ${BST_CHECKED}
    StrCpy $InstallType "user"
  ${Else}
    StrCpy $InstallType "system"
  ${EndIf}
FunctionEnd

; =============================================================================
; Initialization
; =============================================================================

!ifdef WIZARD_DIR
; The welcome and finish pages stretch their side panel to the panel's size, which follows the
; dialog font and so changes shape as well as size with the screen's scale. This puts the picture
; zelium drew for the scale nearest the screen's where the pages load it from, over the 100% one
; MUI has put there.
Function ZeliumGUIInit
  Push $0
  Push $1
  ; The screen's DPI, which this DPI-aware installer is drawn at; 96 is 100%.
  System::Call 'user32::GetDC(p 0) p .r1'
  System::Call 'gdi32::GetDeviceCaps(p r1, i 88) i .r0' ; LOGPIXELSX
  System::Call 'user32::ReleaseDC(p 0, p r1)'
  SetCompress auto
  ${If} $0 >= 264
    File "/oname=$PLUGINSDIR\modern-wizard.bmp" "${WIZARD_DIR}\zelium_wizard_300.bmp"
  ${ElseIf} $0 >= 228
    File "/oname=$PLUGINSDIR\modern-wizard.bmp" "${WIZARD_DIR}\zelium_wizard_250.bmp"
  ${ElseIf} $0 >= 204
    File "/oname=$PLUGINSDIR\modern-wizard.bmp" "${WIZARD_DIR}\zelium_wizard_225.bmp"
  ${ElseIf} $0 >= 180
    File "/oname=$PLUGINSDIR\modern-wizard.bmp" "${WIZARD_DIR}\zelium_wizard_200.bmp"
  ${ElseIf} $0 >= 156
    File "/oname=$PLUGINSDIR\modern-wizard.bmp" "${WIZARD_DIR}\zelium_wizard_175.bmp"
  ${ElseIf} $0 >= 132
    File "/oname=$PLUGINSDIR\modern-wizard.bmp" "${WIZARD_DIR}\zelium_wizard_150.bmp"
  ${ElseIf} $0 >= 108
    File "/oname=$PLUGINSDIR\modern-wizard.bmp" "${WIZARD_DIR}\zelium_wizard_125.bmp"
  ${EndIf}
  SetCompress off
  Pop $1
  Pop $0
FunctionEnd
!endif

Function .onInit
  ; Default to user install; parse command-line flags
  StrCpy $InstallType "user"
  StrCpy $SetupFlags ""
  ${GetParameters} $0

  ${GetOptions} $0 "/SYSTEM" $1
  ${IfNot} ${Errors}
    StrCpy $InstallType "system"
  ${EndIf}
  ClearErrors

  ${GetOptions} $0 "/VERBOSE-LOGGING" $1
  ${IfNot} ${Errors}
    StrCpy $SetupFlags '$SetupFlags --verbose-logging'
  ${EndIf}
  ClearErrors

  ${GetOptions} $0 "/LOG-FILE=" $1
  ${IfNot} ${Errors}
    StrCpy $SetupFlags '$SetupFlags --log-file="$1"'
  ${EndIf}
  ClearErrors

  ; Check for existing system-wide installation
  StrCpy $SystemInstallExists "0"
  ${If} ${FileExists} "$PROGRAMFILES64\${INSTALL_SUBDIR}\Application\chrome.exe"
    StrCpy $SystemInstallExists "1"
    StrCpy $InstallType "system"
  ${EndIf}

  ; Check Windows version (setup.exe requires Windows 10+)
  ${IfNot} ${AtLeastWin10}
    MessageBox MB_OK|MB_ICONSTOP "${PRODUCT_NAME} requires Windows 10 or later."
    Abort
  ${EndIf}

  ; Check architecture matches installer variant
  ${If} "${ARCH}" == "x64"
    ${IfNot} ${IsNativeAMD64}
      MessageBox MB_OK|MB_ICONSTOP "This installer is for x64 systems. Please download the ARM64 installer."
      Abort
    ${EndIf}
  ${ElseIf} "${ARCH}" == "arm64"
    ${IfNot} ${IsNativeARM64}
      MessageBox MB_OK|MB_ICONSTOP "This installer is for ARM64 systems. Please download the x64 installer."
      Abort
    ${EndIf}
  ${EndIf}
FunctionEnd

; =============================================================================
; Main Install Section
; =============================================================================

Section "Install" SecInstall
  StrCpy $InstallFailed ""

  ; Extract setup files to temp directory
  SetOutPath "$TEMP\zelium_install"
  DetailPrint "Extracting installation files..."
  File "${SETUP_EXE}"
  ; setup.exe takes any archive name; the package check (zelium_windows/packaging.py) looks for
  ; helium.7z.
  File /oname=helium.7z "${ARCHIVE_7Z}"

  ; Build setup.exe command line
  StrCpy $0 '"$TEMP\zelium_install\setup.exe" --install-archive="$TEMP\zelium_install\helium.7z" --do-not-launch-chrome'

  ${If} $InstallType == "system"
    StrCpy $0 '$0 --system-level'
  ${EndIf}

  ; Append optional flags (verbose logging, log file)
  StrCpy $0 '$0$SetupFlags'

  ; Run setup.exe
  DetailPrint "Running setup.exe..."
  SetDetailsPrint none
  nsExec::ExecToLog $0
  Pop $SetupExitCode
  SetDetailsPrint both

  ; Handle exit code
  ${Switch} $SetupExitCode
    ${Case} "0"
      ; FIRST_INSTALL_SUCCESS
      DetailPrint "Installation completed successfully."
      ${Break}

    ${Case} "1"
      ; INSTALL_REPAIRED
      DetailPrint "Installation repaired successfully."
      ${Break}

    ${Case} "2"
      ; NEW_VERSION_UPDATED
      DetailPrint "${PRODUCT_NAME} has been updated successfully."
      ${Break}

    ${Case} "3"
      ; EXISTING_VERSION_LAUNCHED
      DetailPrint "Existing ${PRODUCT_NAME} installation is up to date."
      ${Break}

    ${Case} "30"
      ; IN_USE_UPDATED
      DetailPrint "${PRODUCT_NAME} has been updated. Please restart the browser for changes to take effect."
      ${Break}

    ${Case} "4"
      ; HIGHER_VERSION_EXISTS
      DetailPrint "A newer version of ${PRODUCT_NAME} is already installed."
      ${Break}

    ${Case} "7"
      ; INSTALL_FAILED
      DetailPrint "Installation failed."
      MessageBox MB_OK|MB_ICONEXCLAMATION "Installation failed. Please try again."
      StrCpy $InstallFailed "1"
      ${Break}

    ${Case} "9"
      ; OS_NOT_SUPPORTED
      DetailPrint "This operating system is not supported."
      MessageBox MB_OK|MB_ICONEXCLAMATION "${PRODUCT_NAME} requires Windows 10 or later."
      StrCpy $InstallFailed "1"
      ${Break}

    ${Case} "12"
      ; UNCOMPRESSION_FAILED
      DetailPrint "Failed to decompress the installer archive."
      MessageBox MB_OK|MB_ICONEXCLAMATION "Failed to decompress the installer archive. The download may be corrupted."
      StrCpy $InstallFailed "1"
      ${Break}

    ${Case} "14"
      ; INSUFFICIENT_RIGHTS
      DetailPrint "Insufficient privileges."
      MessageBox MB_OK|MB_ICONEXCLAMATION "Insufficient privileges to install ${PRODUCT_NAME}.$\r$\n$\r$\nPlease run the installer as administrator, or choose 'Install for current user only'."
      StrCpy $InstallFailed "1"
      ${Break}

    ${Case} "60"
      ; SETUP_SINGLETON_ACQUISITION_FAILED
      DetailPrint "Another installation is in progress."
      MessageBox MB_OK|MB_ICONEXCLAMATION "Another ${PRODUCT_NAME} installation is already in progress. Please wait for it to complete."
      StrCpy $InstallFailed "1"
      ${Break}

    ${Case} "error"
      DetailPrint "Failed to launch the installer."
      MessageBox MB_OK|MB_ICONEXCLAMATION "Failed to launch the installer. The download may be corrupted."
      StrCpy $InstallFailed "1"
      ${Break}

    ${Case} "timeout"
      DetailPrint "Installation timed out."
      MessageBox MB_OK|MB_ICONEXCLAMATION "Installation timed out."
      StrCpy $InstallFailed "1"
      ${Break}

    ${Default}
      DetailPrint "Installation failed with error code: $SetupExitCode"
      MessageBox MB_OK|MB_ICONEXCLAMATION "Installation failed with error code: $SetupExitCode"
      StrCpy $InstallFailed "1"
      ${Break}

  ${EndSwitch}

  ; Clean up extracted files
  DetailPrint "Cleaning up..."
  Delete "$TEMP\zelium_install\setup.exe"
  Delete "$TEMP\zelium_install\helium.7z"
  RMDir "$TEMP\zelium_install"

  ; Abort if installation failed (prevents finish page from showing success)
  ${If} $InstallFailed == "1"
    Abort
  ${EndIf}
SectionEnd

; =============================================================================
; Finish Page - Launch Function
; =============================================================================

Function LaunchZelium
  ${If} $InstallType == "system"
    Exec '"$PROGRAMFILES64\${INSTALL_SUBDIR}\Application\chrome.exe"'
  ${Else}
    Exec '"$LOCALAPPDATA\${INSTALL_SUBDIR}\Application\chrome.exe"'
  ${EndIf}
FunctionEnd
