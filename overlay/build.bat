@echo off
rem Build top-right resident countdown overlay: GameBuddyOverlay.exe
rem Uses the in-box .NET Framework 4 csc (C#5 only), no SDK/VS/node needed.
rem Output exe is gitignored. Re-run after editing GameBuddyOverlay.cs;
rem game-buddy (main.ensure_overlay) starts it on next launch.
rem NOTE: keep this file ASCII-only, cmd reads .bat in the ANSI codepage.
setlocal
set CSC=%SystemRoot%\Microsoft.NET\Framework64\v4.0.30319\csc.exe
if not exist "%CSC%" set CSC=%SystemRoot%\Microsoft.NET\Framework\v4.0.30319\csc.exe
if not exist "%CSC%" (
  echo csc.exe not found, cannot build
  exit /b 1
)
set FDIR=%SystemRoot%\Microsoft.NET\Framework64\v4.0.30319
"%CSC%" -nologo -noconfig -target:winexe -platform:anycpu -optimize+ -langversion:5 -out:"%~dp0GameBuddyOverlay.exe" -r:"%FDIR%\mscorlib.dll" -r:"%FDIR%\System.dll" -r:"%FDIR%\System.Core.dll" -r:"%FDIR%\System.Drawing.dll" -r:"%FDIR%\System.Windows.Forms.dll" -r:"%FDIR%\System.Web.Extensions.dll" -r:"%FDIR%\System.Net.Http.dll" "%~dp0GameBuddyOverlay.cs"
if errorlevel 1 exit /b 1
echo Build OK: %~dp0GameBuddyOverlay.exe
