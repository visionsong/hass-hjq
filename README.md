# 移动爱家（原和家亲）Home Assistant 集成

本项目 fork 自 [XiaoMiku01/hass-hjq](https://github.com/XiaoMiku01/hass-hjq)。
本分支的主要改动是**修复登录凭证过期后集成静默失效、必须重启 Home Assistant 才能恢复**的问题，
详见下方 [关于登录过期](#关于登录过期)。

> **前置依赖**：需要 Home Assistant 已启用 `ffmpeg` 集成（取图与转码都依赖它）。
> 一般安装 HA OS / Supervised 时自带；Docker 部署请确认镜像内已包含 ffmpeg。

## 支持设备

-   [x] 手机号密码登录
-   [x] 网络摄像头接入
-   [ ] 智能插座开关接入
-   [ ] 其他设备接入（待定）
-   [ ] 摄像头事件上报

## 安装

### 方式一：HACS 自定义存储库（推荐，可自动更新）

1. 打开 HACS → 右上角三个点 → **自定义存储库**。
2. 仓库地址填 `https://github.com/visionsong/hass-hjq`，类别选 **集成（Integration）**，点添加。
3. 在 HACS 中搜索「移动爱家」或「和家亲」，进入后点 **下载**。
4. **重启 Home Assistant**。
5. 「设置」→「设备与服务」→「添加集成」→ 搜索「移动爱家（原和家亲）」。
6. 输入和家亲手机号与密码。

### 方式二：手动安装

1. 下载本仓库 `main` 分支。
2. 把 `custom_components/hass_hjq` 整个目录放到你的 Home Assistant 配置目录下的 `custom_components/` 中。
3. 重启 Home Assistant，然后同上第 5、6 步添加集成。

> 安装后如果集成没有出现在搜索列表里，先检查目录名是否为 `hass_hjq`（不是 `hass-hjq`），
> 再看「设置」→「系统」→「日志」里有没有 `hass_hjq` 相关的报错。

### 装了集成却一个 camera 实体都没有

先看「设置」→「系统」→「日志」里有没有 `custom_components.hacs` 的下载报错，例如：

```
Download failed - Got status code 404 when trying to download
https://github.com/visionsong/hass-hjq/archive/refs/heads/<一串 commit 哈希>.zip
Failed to download zipball
```

出现这个说明 HACS 没能拿到版本号，回退成拿 commit 哈希当分支名去下载，
必然 404。HACS 随即清空集成目录，于是「集成」页面还显示已安装，
但实体一个都不会创建。解决办法：在 HACS 里**重新下载**一次，
或直接改用下面「方式二：手动安装」。本仓库的正常安装前提是
**GitHub Releases 页面上有正式发布版本**，HACS 从那里读取版本号。

如果日志里没有 HACS 报错，而是 `hass_hjq` 的 `camera` 平台加载失败
（提示 `haffmpeg` / `ffmpeg` 相关 `ModuleNotFoundError` 或 `ImportError`），
说明容器内缺少 ffmpeg 支持。0.2.2 起已把 ffmpeg 相关导入改为惰性加载：
缺 ffmpeg 只会导致**截图不可用**，直播流和实体本身不受影响，
不会再出现整个平台加载失败、一个实体都没有的情况。

## 相关问题

1. 和家亲的监控只有网络流, 没有发现 rstp/onvif 本地流
2. 暂时无法接入 Homekit, 原因可能是网络流只有 h265 编码, 但是 homekit 需要 h264 的视频流 (待解决)  

## 关于登录过期

和家亲会下发多级短期凭证，任何一级失效都会让集成拿不到流：

| 凭证 | 来源 | 有效期 |
| --- | --- | --- |
| 会话 cookie (`hjq_token` / `passId`) | 手机号密码登录 | 数小时~1 天 |
| 视频鉴权 (`AuthorizationToken`) | `loginByHJQToken` | 数小时~1 天 |
| 摄像头 `jwtoken` | 设备列表接口 | 随视频鉴权一起失效 |
| 直播地址签名 | 取流接口 | 约 1 小时 |

旧版本只在启动时登录一次，凭证过期后集成会静默失效，必须重启 Home Assistant 才能恢复。现在的处理方式：

- 视频鉴权到期前**主动刷新**，不必等到报错；
- 任何请求识别到鉴权失效（HTTP 401/403、`USER_TOKEN_OUTOFDATE`、返回体无 `data`）都会**重新完整登录**（会话 cookie + 视频鉴权一起换），并重试一次；
- 取流失败时**连带更新摄像头的 `jwtoken`**；
- 重登只允许一次，不会无限递归；并发失效时只登录一次，其余任务复用结果。

因此正常情况下不再需要重启 Home Assistant。


## 免责声明（Disclaimer）

本项目的代码及相关文档是出于开源社区贡献的目的开发和发布，旨在为 [Home Assistant](https://github.com/home-assistant) 提供兼容性支持和功能扩展。作者不对任何个人或组织使用本代码所造成的任何直接或间接后果承担责任。该代码及其衍生产品仅限于合法用途，用户需自行确保其在使用本项目时遵守相关法律法规，包括但不限于知识产权和逆向工程相关的法律条款。

本项目代码基于 [Apache License 2.0](./LICENSE) 许可证发布，用户可以根据该许可证的条款自由使用、修改和分发本项目代码，但需保留原始的版权声明。

**免责声明要点**：

1. 本代码和项目仅出于学习、研究和开源社区贡献的目的，作者不保证代码的准确性、完整性和可用性。
2. 用户需自行承担使用本代码的法律责任，并自行确保其在使用该代码时未侵犯任何第三方的权利。
3. 本代码未与任何官方产品或服务相关联，亦不代表任何第三方利益。
4. 作者不对任何因使用本项目代码而导致的损害、数据丢失或其他任何损失承担责任。
5. **如果您认为本项目中的任何部分侵犯了您的合法权益，请立即通过 <xiao@m1ku.de> 与作者联系，作者将在确认后尽快删除相关内容。**

使用本代码即表示您同意以上免责声明内容。
