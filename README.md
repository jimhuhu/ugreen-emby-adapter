# ugreen-emby-adapter

把**绿联影视中心**（UGREEN Video Center）自带的 Emby 兼容层（`5443`）补齐为 **Symedia / MoviePilot** 可直接接入的 Emby 服务器，并支持通过「刷新」真正触发影视中心媒体库扫描。

- 仓库地址：<https://github.com/jimhuhu/ugreen-emby-adapter>
- 预构建镜像（amd64 + arm64 双架构 tar）：[Releases](https://github.com/jimhuhu/ugreen-emby-adapter/releases/latest)
- **部署与使用教程（带界面截图）**：[`tutorial/部署与使用教程.md`](tutorial/部署与使用教程.md) ｜ [`tutorial/部署与使用教程.html`](tutorial/部署与使用教程.html)
- 详细部署步骤 / 排查表：[`DEPLOY.md`](DEPLOY.md)
- 相关文章（博客）：<https://zsbj.top/1024.html>

## 它解决什么问题

绿联影视中心的 5443 端口是一个 Emby 兼容层，但接口不完整（缺 `Users`、全局 `Items`、`Refresh` 等，且不能触发真实扫描），Symedia / MoviePilot 直接连不上。

本项目在 `8097` 端口提供一个补全版 Emby 接口：

- 缺失的接口**合成 / 改写**（`Users`、`Items`、`VirtualFolders`、`UserData`、`Latest` 等）
- 其余请求**原样转发**到 `5443`
- `POST /emby/Library/Refresh`、`/emby/Items/media-lib-<id>/Refresh` 通过影视中心内部 socket（`/var/ugreen/video_serv.sock`）**真正触发扫描**
- 自带管理页 `/ui`（概览、媒体库、单库增量扫描 / 重扫、日志）与首次部署引导 `/setup`

```
 Symedia / MoviePilot  ──Emby API──▶  适配器 :8097  ──▶  影视中心 Emby 兼容层 :5443
 (按普通 Emby 服务器接入)              │
                                       └──▶ /var/ugreen/video_serv.sock（触发扫描）
```

## 快速开始

> 完整图文教程见 [`tutorial/部署与使用教程.md`](tutorial/部署与使用教程.md)。下面是最短路径。

### 方式 A：预构建镜像（推荐）

从 [Releases](https://github.com/jimhuhu/ugreen-emby-adapter/releases/latest) 下载 `ugreen-emby-adapter-1.0.0-multiarch.tar.gz`（约 40MB，内含 amd64 + arm64 两个 tag）：

```bash
docker load -i ugreen-emby-adapter-1.0.0-multiarch.tar.gz
# ARM 机器（绿联 NAS，uname -m = aarch64）
docker tag ugreen-emby-adapter:1.0.0-arm64 ugreen-emby-adapter:1.0.0
# x86 机器（uname -m = x86_64）
# docker tag ugreen-emby-adapter:1.0.0-amd64 ugreen-emby-adapter:1.0.0
```

`docker-compose.yaml`（镜像模式）：

```yaml
services:
  ugreen-emby-adapter:
    image: ugreen-emby-adapter:1.0.0
    container_name: ugreen-emby-adapter
    network_mode: host          # 访问本机 5443 / socket，并对外提供 8097
    restart: unless-stopped
    user: "0:0"                 # video_serv.sock 仅 root 可连
    volumes:
      - ./data:/data            # 配置 + 日志（空目录也行，首次进 /setup 引导）
      - /var/ugreen:/var/ugreen # 必需：video_serv.sock
```

### 方式 B：源码挂载（开发 / 改代码）

```yaml
services:
  ugreen-emby-adapter:
    image: python:3.11-alpine
    container_name: ugreen-emby-adapter
    network_mode: host
    restart: unless-stopped
    user: "0:0"
    working_dir: /app
    volumes:
      - ./:/app
      - /var/ugreen:/var/ugreen
    environment:
      UGREEN_EMBY_ADAPTER_CONFIG: /app/ugreen-emby-adapter.json
      UGREEN_EMBY_ADAPTER_LOG: /app/logs/ugreen-emby-adapter.log
    command: ["python3", "/app/ugreen-emby-adapter.py"]
```

### 启动 & 首次引导

```bash
sudo docker compose up -d
```

首次部署（还没有配置文件）会进入引导模式，浏览器打开 `http://<NAS_IP>:8097/setup`：

1. 页面自动做环境检测（影视中心 5443 是否可达、扫描通道 socket 是否存在）
2. 填**影视中心「用户」里的媒体服务器账号 + 密码**（不是 UGOS 系统登录账号）
3. 点「测试登录」→ 显示 `User.Id` 等（`user_id` 自动保存，不用填）→ 点「保存并启动」
4. 容器自动写入配置（权限 600）并重启进程，页面自动跳到管理页 `/ui`

之后管理页：`http://<NAS_IP>:8097/ui`（局域网直连，无鉴权）。

## 接入 Symedia / MoviePilot

| 字段 | 值 |
|---|---|
| host / 服务器地址 | `http://127.0.0.1:8097`（同机 host 网络；bridge 网络写 NAS 局域网 IP `http://<NAS_IP>:8097`） |
| api_key / API 密钥 | **任意非空字符串即可**（如 `ugreen-adapter`）；适配器转发前会丢弃客户端带的 `api_key` / `x-emby-token`，换成自己内存里的 AccessToken（401 自动重登），填的值过期也不影响 |
| 账号 / 密码（若表单要求） | 影视中心媒体服务器账号；实际登录由适配器完成 |

## 配置字段（`ugreen-emby-adapter.json`，chmod 600）

| 字段 | 说明 |
|---|---|
| `upstream` | 影视中心 Emby 兼容层地址，默认 `https://127.0.0.1:5443` |
| `username` / `password` | 影视中心「媒体服务器」账号密码 |
| `user_id` | 可留空；登录时自动从响应 `User.Id` 获取 |
| `listen` / `listen_host` | 监听端口与地址，默认 `8097` / `0.0.0.0` |
| `vs_sock` | 影视中心内部 socket，默认 `/var/ugreen/video_serv.sock` |
| `gateway_uid` / `gateway_username` / `gateway_role` | 调 socket 时带的内部信任头，默认 `1000` / `admin` / `admin`（一般不用改） |
| `verbose` | 调试日志开关 |

## 自检

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8097/emby/Users   # 期望 200
curl -s http://127.0.0.1:8097/ui/api/overview                              # ok:true、upstream.reachable=true、socket.ok=true
curl -s http://127.0.0.1:8097/ui/api/libraries                             # 列出媒体库
```

## 兼容性与已知限制

- 依赖影视中心**非公开内部接口**（`video_serv.sock`、`media_lib/*` 等），仅在绿联 DH 系列（aarch64）+ UGREEN Video Center v1.1.0 上验证过，其它型号 / 固件可能不同
- 仅实现 Symedia / MoviePilot 接入所需的 Emby 路由；**未支持**：`DELETE /emby/Items/{id}`、Emby 反向 webhook、`RemoteImages`、`Items/Filters`、`ScheduledTasks`、`Sessions` 查询；返回的媒体条目不含 `Path` 字段
- 管理页与 8097 接口**无鉴权**，请只在可信局域网使用，不要直接暴露公网
- 镜像 tar 内是两个单架构 tag（docker-archive 不支持 manifest list）；`docker load` 后按机器架构挑一个 `docker tag` 即可
- 仅支持 Python 3.11+ / Docker（host 网络、root），依赖极少（仅标准库）

## 免责声明

- 本项目为**个人开发的开源工具**，与绿联（UGREEN）官方**没有任何关系**，未获官方授权、认可或支持；请勿将其称为"官方"方案。
- 适配器通过影视中心**未公开的内部接口**（`video_serv.sock`、`media_lib/*`）实现扫描触发等功能。这些接口可能随固件 / 固件更新而变更，导致功能失效或行为异常。
- **使用风险自负**：因使用本项目导致的任何数据损坏、媒体库异常、服务中断或其它直接 / 间接损失，作者不承担责任。
- 请自行确保你对 NAS 与影视中心数据有备份；影视中心账号密码仅保存在你本机的配置文件中（权限 600），请勿泄露或提交到公开仓库。
- 本项目按「现状（AS IS）」提供，不附带任何明示或暗示的担保（包括但不限于适销性、特定用途适用性）。

## License

[MIT](LICENSE)
