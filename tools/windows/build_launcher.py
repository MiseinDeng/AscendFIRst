"""Build the standalone Web tray launcher with Windows .NET Framework csc."""

import os
from pathlib import Path
import subprocess
import tempfile
from xml.etree import ElementTree
from xml.sax.saxutils import quoteattr


ROOT = Path(__file__).resolve().parents[2]
SOURCE = Path(__file__).with_name("Launcher.cs").resolve()
ICON = SOURCE.with_name("App-C.ico")
TRAY_ICON = SOURCE.with_name("Tray-B.ico")
TRAY_REVERSE = SOURCE.with_name("Tray-B-reverse.ico")
OUTPUT = ROOT / "AscendFIRst.exe"


def find_compiler():
    frameworks = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET"
    for directory in ("Framework64", "Framework"):
        compiler = frameworks / directory / "v4.0.30319" / "csc.exe"
        if compiler.is_file():
            return compiler
    raise FileNotFoundError("找不到 Windows .NET Framework 4.x 自带的 csc.exe。")


def tray_layout():
    """Embed the project's vector master and use the shell theme for its ink."""
    logo = ElementTree.parse(ROOT / "frontend/src/brand/B-Horizontal.svg").getroot()
    x, y, width, height = map(int, logo.attrib["viewBox"].split())
    shapes = [f'<Canvas Width="{width}" Height="{height}"><Canvas Canvas.Left="{-x}" Canvas.Top="{-y}">']
    colors = {"#EB252C": "Red", "#111111": "Mark"}

    def append(node, fill=None):
        ink = node.get("fill", fill)
        if node.get("transform"):
            transform = node.attrib["transform"].replace("translate(", "").replace(") scale(", " ").rstrip(")")
            values = list(map(float, transform.split()))
            dx = values[0]
            dy = values[1] if len(values) >= 2 else 0
            scale = values[2] if len(values) == 3 else 1
            shapes.append(f'<Canvas RenderTransform="{scale} 0 0 {scale} {dx} {dy}">')
        if node.tag.endswith("}path"):
            shapes.append(f'<Path Fill="{{DynamicResource {colors[ink]}}}" Data={quoteattr(node.attrib["d"])}/>')
        for child in node:
            append(child, ink)
        if node.get("transform"):
            shapes.append("</Canvas>")

    append(logo)
    shapes.append("</Canvas></Canvas>")
    template = SOURCE.with_name("TrayPanel.xaml").read_text(encoding="utf-8")
    return template.replace("<!-- project-logo -->", "".join(shapes))


def compile_launcher(output, *, harness=None):
    compiler = find_compiler()
    with tempfile.TemporaryDirectory(prefix=".launcher-", dir=output.parent) as scratch:
        candidate = Path(scratch) / output.name
        panel = Path(scratch) / "TrayPanel.xaml"
        panel.write_text(tray_layout(), encoding="utf-8")
        wpf = compiler.parent / "WPF"
        command = [str(compiler), "/nologo", "/optimize+", "/platform:anycpu", "/codepage:65001",
                   "/reference:System.Windows.Forms.dll", "/reference:System.Drawing.dll",
                   "/reference:System.Web.Extensions.dll", "/reference:System.Xaml.dll",
                   *(f"/reference:{wpf / name}.dll" for name in ("WindowsBase", "PresentationCore", "PresentationFramework")),
                   f"/win32icon:{ICON}", f"/win32manifest:{SOURCE.with_name('Launcher.manifest')}",
                   f"/resource:{TRAY_ICON},AscendFIRst.TrayB", f"/resource:{TRAY_REVERSE},AscendFIRst.TrayBReverse",
                   f"/resource:{panel},AscendFIRst.TrayPanel", f"/out:{candidate}",
                   *(["/target:exe", "/main:Preview"] if harness else ["/target:winexe"]),
                   str(SOURCE), str(SOURCE.with_name("TrayPanel.cs"))]
        if harness:
            command.append(str(harness))
        result = subprocess.run(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise SystemExit(result.stdout.decode("oem", errors="replace"))
        candidate.replace(output)


def main():
    if os.name != "nt":
        raise SystemExit("请在 Windows 上构建托盘启动器。")
    compile_launcher(OUTPUT)
    print(OUTPUT)


if __name__ == "__main__":
    main()
