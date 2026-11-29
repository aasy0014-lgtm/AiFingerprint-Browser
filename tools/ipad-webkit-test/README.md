# iPad WebKit 兼容性测试

在 iPadOS 16.4 及以上运行的独立测试 App。`WKWebView` 从应用包加载测试页，读数仅显示在页面内。横竖屏和可调整大小的 iPad 窗口均可用于测试。

## 在 iPad 上运行

1. 解锁已连接的 iPad。在「设置 → 隐私与安全性 → 开发者模式」开启，重启后在设备上确认。
2. 用 Xcode 打开 `iPadWebKitTest.xcodeproj`。在目标的 **Signing & Capabilities** 选择自己的 **Team**，保持自动签名开启。首次使用可在 Xcode 的 **Settings → Apple Accounts** 登录。
3. 选中 `iPadWebKitTest` scheme 和连接的 iPad，按 `⌘R`。设备上会出现「WebKit 测试」。
4. 如需检查 DOM 或控制台，在 iPad 的 Safari 设置中开启 Web 检查器，再从 Mac Safari 的「开发」菜单选中设备和测试页。App 的 Debug 构建启用了 `WKWebView.isInspectable`。

## 验证项目

- 切换 **边到边布局**，对照 `cover` 和 `auto` 的布局视口及四边安全区。横竖屏各测一次。安全区数值随窗口、方向和显示区域变化。
- 点 **轻点这里**，检查触摸计数和按钮激活计数。外接键盘或鼠标激活按钮时，触摸计数可能保持不变。
- 点 **键盘测试** 输入框，检查键盘弹出和收起时的可见视口与输入框位置。
- 分别滚动测试框和页面，检查对应偏移是否更新。在页面底部点 **回到顶部**。

## 构建检查

在此目录执行以下命令可验证真机架构构建。直接从 Xcode 在设备上运行时使用自动签名。

```sh
xcodebuild -project iPadWebKitTest.xcodeproj \
  -scheme iPadWebKitTest -destination 'generic/platform=iOS' \
  -derivedDataPath "$(mktemp -d)" CODE_SIGNING_ALLOWED=NO build
```
