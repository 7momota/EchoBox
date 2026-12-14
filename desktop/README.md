# EchoBox Desktop（Windows 桌面客户端）

轻量级原生 Windows 桌面客户端（基于 Rust + Tauri v2 + Windows 原生 WebView2），开箱即用，并与你的 Android 手机端通过同一个 EchoBox 自托管服务器实时双向同步。

## 核心特点

- **免安装、傻瓜式连接**：解压后双击 `EchoBox.exe`，填入与 Android 手机端一致的服务器 HTTPS 地址与 `ACCESS_TOKEN` 即可同步；也支持一键填入本机 `http://127.0.0.1:8000`。
- **全局快捷键秒收（`Ctrl+Shift+E`）**：在任意软件或浏览器中按下 `Ctrl+Shift+E`（冲突时自动回退 `Alt+Shift+E`），立即呼出轻量悬浮速记窗并自动抓取剪贴板，按 `Ctrl+Enter` 一键投递，手机端实时可见。
- **系统托盘驻留 & 开机自启**：关闭主窗口自动收进右下角系统托盘，支持免管理员权限开启开机自启与多服务器一键切换。
- **安全边界与加密存储**：远程服务器强制 HTTPS（仅本机回环允许 HTTP），`ACCESS_TOKEN` 经 Windows DPAPI (`CryptProtectData`) 加密保存于当前用户配置目录，绝不以明文落盘，也不向第三方来源暴露凭据。

## 从源码构建（Windows x64）

依赖：Rust (`stable-x86_64-pc-windows-gnu` + WinLibs MinGW64，或 `stable-x86_64-pc-windows-msvc`)。

```powershell
# 在仓库根目录执行，产物输出到 dist-desktop/
powershell -ExecutionPolicy Bypass -File .\desktop\build-windows.ps1
```

运行 Rust 单元测试：

```powershell
cd desktop\src-tauri
cargo test --lib
```
