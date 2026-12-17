# Windows 托盘 B 图标生成

`generate_tray_icons.cjs` 从 `frontend/src/brand/` 下的 `B-Symbol.svg` 和 `B-Symbol-reverse.svg` 生成 `Tray-B.ico` 和 `Tray-B-reverse.ico`。每个图标包含 16、20、24、28、32、36、40、48、64、96 像素十档，供 Windows 按任务栏缩放选用。

在主工程根目录打开 PowerShell，用 Node.js 20.19 或以上版本和可选开发依赖 `sharp@0.35.5` 复现。下面把依赖和 npm 缓存放在独立的临时目录。

```powershell
$trayTools = Join-Path ([IO.Path]::GetTempPath()) ('ascendfirst-tray-' + [guid]::NewGuid())
npm install --prefix $trayTools --cache (Join-Path $trayTools 'npm-cache') --no-save --no-package-lock --no-audit --no-fund sharp@0.35.5
```

`--check` 在内存生成两个图标并逐字节比较 `tools/windows/` 中的文件，出现差异时返回非零。`--out-dir` 把生成结果写入一个新目录，已有目录会被拒绝。

```powershell
$previousNodePath = $env:NODE_PATH
try {
    $env:NODE_PATH = Join-Path $trayTools 'node_modules'
    node tools/windows/generate_tray_icons.cjs --check
    # 需要查看生成文件时，取消下面一行的注释。
    # node tools/windows/generate_tray_icons.cjs --out-dir (Join-Path $trayTools 'icons')
} finally {
    $env:NODE_PATH = $previousNodePath
}
```

逐字节复现已在 Windows 上用 `sharp 0.35.5`、libvips `8.18.7` 和 librsvg `2.63.2` 验证。`build_launcher.py` 会把主工程中的两个 ICO 文件嵌入启动器。
