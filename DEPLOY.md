# 部署教程：ugreen-emby-adapter（绿联影视中心 → Emby 适配层）

把绿联 NAS「影视中心」的 Emby 兼容层（5443）包装成标准一点的 Emby 服务，供 **Symedia / MoviePilot** 等客户端使用，并支持「刷新」真正触发影视中心扫描。

> 实测环境：绿联 NAS（aarch64）、UGREEN Video Center v1.1.0、Symedia v2.0.0.1-beta、Docker 29.x / compose v5。
> 依赖影视中心未公开的内部接口（`/var/ugreen/video_serv.sock` 与 `media_lib/*`），其他型号/固件版本可能不同，按第 7 节自检确认。
>
> 项目仓库：<https://github.com/jimhuhu/ugreen-emby-adapter>（更新、问题反馈、预构建镜像见 Releases）｜ 相关文章：<https://zsbj.top/1024.html>
> 免责声明：个人开源项目，与绿联（UGREEN）官方无关、未获授权或认可，依赖非公开接口且可能随固件更新失效，使用风险自负，详见 README。

---

## 1. 需要准备什么

| 项 | 要求 |
|---|---|
| 绿联 NAS | 已安装并启用「影视中心」（有媒体库、至少一个媒体服务器用户） |
| 管理员 SSO 账号 | 能用 SSH 登录且 `sudo` 可用（连 socket 要 root） |
| Docker | NAS 应用中心装好 Docker，`docker compose version` 有输出 |
| 文件 | 本目录 4 个文件：`ugreen-emby-adapter.py`、`adapter.config.example.json`、`docker-compose.yaml`、`README.md` |

下文用 `$DIR` 表示放到 NAS 上的目录，建议放 NAS 的 Docker 模块目录（本例：`/volume1/docker/ugreen-emby-adapter`；compose 用相对路径，放任意目录都能跑）。

**上传文件**（二选一）：

```bash
# 从你电脑上传（PowerShell / 终端）
scp -P 22 ugreen-emby-adapter.py adapter.config.example.json docker-compose.yaml README.md \
    <用户名>@<NAS_IP>:/volume1/docker/ugreen-emby-adapter/
```

或直接在 NAS 的「文件管理 / SMB」的 Docker 目录（`docker` 共享，即 `/volume1/docker`）里新建 `ugreen-emby-adapter/` 把文件拷进去。

---

## 2. 在影视中心准备账号（`user_id` 自动获取）

1. 打开影视中心 → 用户/设置，确认或新建一个媒体服务器用户（**这是影视中心的账号，不是 UGOS 系统账号**，两者不通用）。
2. 记下账号和密码即可，**`user_id` 不用查**：适配器启动登录时会从响应里自动取 `User.Id`（示例：`91000`）。
3. 可选——想顺便确认账号可用或拿一个 `AccessToken` 当客户端 `api_key`：

```bash
curl -sk -X POST https://127.0.0.1:5443/emby/Users/AuthenticateByName \
  -H 'X-Emby-Authorization: MediaBrowser Client="test", Device="curl", DeviceId="test-1", Version="1.0.0"' \
  -H 'Content-Type: application/json' \
  -d '{"Username":"你的影视中心账号","Pw":"你的密码"}'
```

响应示例（截取）：

```json
{"AccessToken":"xxxx","User":{"Id":"91000","Name":"your-username","ServerId":"ugreen-video-serv",...}}
```

- `User.Id` → 适配器自动从登录响应获取，无需写进配置（配置里填了也会被登录响应覆盖）
- `AccessToken` → 可留作客户端 `api_key` 填写用（不填也行，见第 6 节）

---

## 3. 首次部署引导（推荐，不用手写配置）

容器启动时如果**还没有配置文件**，或者配置里没有 `username` / `password`，会自动进入**引导模式**：

1. `sudo docker compose up -d` 启动容器（见第 4 节，compose 文件与 `ugreen-emby-adapter.py` 需在目录里，配置文件可以没有）；
2. 浏览器打开 `http://<NAS_IP>:8097/setup`（此时访问 `/` 或 `/ui` 也会跳到这里）；
3. 页面自动做环境检测：影视中心 `127.0.0.1:5443` 是否可达、扫描通道 `video_serv.sock` 是否存在；
4. 填**影视中心账号 + 密码**（就是第 2 步那个媒体服务器账号），点「测试登录」→ 页面显示 `User.Id`、昵称、服务器 ID；`user_id` 自动保存，不用填；
5. 点「保存并启动」→ 适配器把配置写入 `ugreen-emby-adapter.json`（权限 600）→ 进程自动重启进入正常模式 → 页面自动跳到管理页 `/ui`。

高级选项（页面里折叠）：监听端口（默认 8097）、UGOS 管理员用户名（触发扫描用，可留空）。

引导接口（排查用）：

```bash
curl -s http://127.0.0.1:8097/setup/api/state        # need_setup / upstream.reachable / socket.exists
curl -s -X POST http://127.0.0.1:8097/setup/api/test -H 'Content-Type: application/json' \
     -d '{"username":"你的影视中心账号","password":"你的密码"}'
```

### 也可以手写配置（老办法）

```bash
cd /volume1/docker/ugreen-emby-adapter
cp adapter.config.example.json ugreen-emby-adapter.json
chmod 600 ugreen-emby-adapter.json
nano ugreen-emby-adapter.json        # 或 vim
```

有配置文件且填了账号密码就不会进引导模式，直接正常启动。字段说明：

| 字段 | 填什么 |
|---|---|
| `upstream` | 默认 `https://127.0.0.1:5443`，不要改（影视中心 Emby 兼容层） |
| `username` / `password` | 第 2 步的影视中心账号密码（明文存 json，务必 `chmod 600`） |
| `user_id` | **可留空**（推荐）：启动登录时自动取响应里的 `User.Id`；填了也会被登录响应覆盖 |
| `listen` | 监听端口，默认 **8097**（被占用就换一个，客户端 host 同步改） |
| `listen_host` | `0.0.0.0` = 局域网可访问管理页；只本机用改 `127.0.0.1`（需 SSH 隧道） |
| `verbose` | 调试日志开关，平时 `false` |
| `vs_sock` | 默认 `/var/ugreen/video_serv.sock` |
| `gateway_uid` / `gateway_username` / `gateway_role` | 你的 **UGOS 管理员** uid 与用户名（`id` 命令可看；默认 `admin`，不是你机器的管理员就换成你的），role 保持 `admin`。用于 socket 内部信任头，触发扫描 |

启动前确认端口空闲：

```bash
ss -ltn | grep ':8097 ' || echo free
```

---

## 4. 启动容器

```bash
cd /volume1/docker/ugreen-emby-adapter
mkdir -p logs
sudo docker compose up -d
sudo docker compose ps
sudo docker logs --tail 20 ugreen-emby-adapter
```

**首次部署（目录里没有 `ugreen-emby-adapter.json`）** 日志会是：

```
setup mode: config missing/incomplete (/app/ugreen-emby-adapter.json) -> open http://<nas-ip>:8097/setup
```

这时去浏览器打开 `http://<NAS_IP>:8097/setup`，按第 3 节完成引导即可（保存后进程自动重启，无需手动 restart）。

正常日志应出现：

```
upstream login ok server_id=ugreen-video-serv
adapter starting on 0.0.0.0:8097 upstream=127.0.0.1:5443 user=<你的账号> uid=<User.Id>
```

> 容器以 `network_mode: host`、`user: root` 运行：既要访问 `127.0.0.1:5443` 与 root-only 的 socket，又要对外提供 8097。
> `docker-compose.yaml` 把**整个模块目录挂到 `/app`**（`./:/app`，rw），所以 `$DIR` 放哪都行；日志会写到 `$DIR/logs/`（目录不存在会自动创建）。另一个挂载 `/var/ugreen` 是系统路径，必须保留。日志时间由程序内固定 UTC+8 生成，无需挂载 `/etc/localtime` 或设置 `TZ`。

---

## 5. 验证

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8097/emby/Users       # 期望 200
curl -s http://127.0.0.1:8097/ui/api/overview                                  # upstream.reachable=true, socket.ok=true
curl -s http://127.0.0.1:8097/ui/api/libraries                                 # 应列出你的影视中心媒体库
curl -s -X POST http://127.0.0.1:8097/ui/api/scan \
     -H 'Content-Type: application/json' -d '{"lib":<库id>,"scan_type":1}'      # 期望 {"ok":true,...,"code=200"}
```

浏览器打开管理页：`http://<NAS_IP>:8097/ui`（状态卡 / 媒体库表 / 扫描按钮 / 最新日志）。库 id 在 `/ui/api/libraries` 里看（例：21 电影、20 电视…）。

---

## 6. 接入客户端

**Symedia**（插件 → EmbyServer → 添加/编辑）：

| 字段 | 值 |
|---|---|
| 名称 | 任意，如「绿联影视中心」 |
| host | `http://127.0.0.1:8097`（Symedia 是 host 网络；若你的 Symedia 是 bridge 网络，改成宿主机网关 IP，如 `http://172.x.0.1:8097`） |
| api_key | **任意非空即可**（想省事直接填 `ugreen-adapter`；推荐填第 2 步的 AccessToken；适配器转发时会换成自己维护的 token，填的值过期也不影响） |
| 开关 | 开 |

> **API 密钥到底填什么？** 这一栏只是占位符：适配器转发前会把客户端带的 `api_key` / `x-emby-token` 丢掉，换成自己登录换来的 `AccessToken`（上游 401 自动重登），所以填任意非空字符串都行，过期也不影响；想填真的就用第 2 步 curl 响应里的 43 位 `AccessToken`（`grep -o '"AccessToken":"[^"]*"'` 可提取）。
> 如果表单还要求 Emby 用户名 / 密码，填影视中心「媒体服务器」的账号密码即可，实际登录由适配器完成；配好之后不用跟着 token 过期改。

保存后点测试应显示「连接成功」；媒体库列表、搜索、最近入库、刷新均可验证。

**MoviePilot**（设置 → 媒体服务器 → Emby）同理：host 指向适配器，api_key 任意非空。MP 容器若不是 host 网络，host 要写 NAS 的局域网 IP（如 `http://<NAS_IP>:8097`）。

---

## 7. 自检与排查

| 现象 | 排查 |
|---|---|
| 容器起不来/秒退 | `sudo docker logs ugreen-emby-adapter`；多半是 json 不存在、语法错或挂载路径不对 |
| 日志无 `upstream login ok`，请求 401 | 账号密码错，或用了 UGOS 账号而不是影视中心账号；用第 2 步 curl 先确认能登录 |
| `/ui/api/overview` 里 `upstream.reachable=false` | 影视中心没起或 5443 不通；`curl -sk https://127.0.0.1:5443/emby/System/Info` 看是否 200 |
| `socket.ok=false` / 日志 `socket error` | 容器没以 root 跑（`user: "0:0"`）、没挂 `/var/ugreen`，或 `ls -l /var/ugreen/video_serv.sock` 不存在（固件差异/影视中心未安装） |
| 点扫描返回 code≠200 | 看返回 msg；确认 `media_lib_set_id` 是数字（`/ui/api/libraries` 里的 `id`），`gateway_uid/username` 是否你机器上的管理员 |
| 局域网打不开 `/ui` | `listen_host` 是否为 `0.0.0.0`；NAS 防火墙是否放行 8097 |
| 媒体库为空 / Views 空 | 影视中心还没建库，或该用户无媒体库权限 |
| 客户端提示连不上 | 先在本机 `curl http://127.0.0.1:8097/emby/Users`；跨容器（bridge）场景改 host 为宿主机 IP |

---

## 8. 升级、改配置、回滚

```bash
cd /volume1/docker/ugreen-emby-adapter
sudo docker compose restart                 # 只改了 json
sudo docker compose up -d                   # 换了 py 或 compose（重建）
sudo docker compose down                    # 停用/卸载（无系统残留）
```

- 日志：`logs/ugreen-emby-adapter.log`（容器内路径 `/app/logs/…`）
- 旧版 systemd 方案已废弃，不适用于新部署；如从旧环境迁移，停旧服务并删 unit 即可。
- 更新固件/影视中心后建议回归第 5 节 4 条命令；若 `upstream.reachable=false` 或扫描参数失效，多为绿联改动了内部接口，需要调整适配器。

---

## 9. 安全与兼容性提示

- **无鉴权**：管理页和 8097 接口没有登录；`listen_host=0.0.0.0` 只建议在可信局域网使用。不要在公网暴露（必须公网访问时前面加带鉴权的反向代理，或改回 `127.0.0.1` 用 SSH 隧道）。
- **凭据**：`ugreen-emby-adapter.json` 含明文密码，权限保持 `600`，不要提交到代码仓库或发给别人。
- **非公开接口**：适配器依赖影视中心 Emby 兼容层与 `video_serv.sock` 内部通道，非官方接口，固件更新可能改变行为；型号差异（其它绿联型号）未验证，先按第 5 节自检后再接入客户端。
- **已知不支持**：删除媒体（`DELETE /emby/Items/{id}`）、Emby 反向 webhook、`RemoteImages`、`Items/Filters`、`ScheduledTasks`、`Sessions` 查询；条目不含 `Path` 字段。

---

## 10. 文件清单

| 文件 | 作用 |
|---|---|
| `ugreen-emby-adapter.py` | 主程序（Python 3 标准库，无第三方依赖） |
| `ugreen-emby-adapter.json` | 你的配置（600）：首次部署引导保存时自动生成，也可由样例复制手写 |
| `adapter.config.example.json` | 配置样例 |
| `docker-compose.yaml` | 容器编排 |
| `Dockerfile` / `.dockerignore` | 自建镜像用 |
| `dist/` | 预构建镜像包（多架构 tar）+ `SHA256SUMS.txt` |
| `logs/` | 运行日志目录（自动创建） |
| `README.md` | 模块说明与运维备忘 |



---

## 11. 预构建镜像（双架构 tar，免构建）

`dist/ugreen-emby-adapter-1.0.0-multiarch.tar.gz`（约 40MB，SHA256 见 `dist/SHA256SUMS.txt`）里是同一份程序的**两个单架构镜像 tag**：

| 架构 | 镜像 tag | 大小 |
|---|---|---|
| x86_64 / amd64 | `ugreen-emby-adapter:1.0.0-amd64` | 54.8MB |
| arm64 / aarch64 | `ugreen-emby-adapter:1.0.0-arm64`（绿联等 ARM NAS 用这个） | 59.1MB |

```bash
docker load -i ugreen-emby-adapter-1.0.0-multiarch.tar.gz
# 按机器架构选一个改名为通用 tag
docker tag ugreen-emby-adapter:1.0.0-arm64 ugreen-emby-adapter:1.0.0     # ARM 机器
# docker tag ugreen-emby-adapter:1.0.0-amd64 ugreen-emby-adapter:1.0.0   # x86 机器
docker images | grep ugreen-emby-adapter
```

镜像内容与默认路径：

- 基于 `python:3.11-alpine`，仅内置 `ugreen-emby-adapter.py`（`/opt/ugreen-emby-adapter/`，纯标准库无第三方依赖）
- 数据目录 `/data`：`UGREEN_EMBY_ADAPTER_CONFIG=/data/ugreen-emby-adapter.json`、`UGREEN_EMBY_ADAPTER_LOG=/data/logs/ugreen-emby-adapter.log`
- `/data` 空（没有配置）时首次启动自动进入 `/setup` 引导模式；`EXPOSE 8097`
- entrypoint：`python3 /opt/ugreen-emby-adapter/ugreen-emby-adapter.py`

用镜像的 compose 片段（替代第 4 节的 `python:3.11-alpine` + 挂载源码方式）：

```yaml
services:
  ugreen-emby-adapter:
    image: ugreen-emby-adapter:1.0.0
    container_name: ugreen-emby-adapter
    network_mode: host
    restart: unless-stopped
    user: "0:0"                    # video_serv.sock 仅 root 可连
    volumes:
      - ./data:/data               # 配置与日志（空目录也行，首次进 /setup 引导）
      - /var/ugreen:/var/ugreen    # 必需：video_serv.sock
```

启动后同第 3 节：浏览器打开 `http://<NAS_IP>:8097/setup` 填账号密码即可。

自己重新构建：

```bash
docker build --platform linux/arm64 -t ugreen-emby-adapter:1.0.0-arm64 .   # ARM 主机
docker build --platform linux/amd64 -t ugreen-emby-adapter:1.0.0-amd64 .   # x86 主机
# 实测：ARM 主机上也能直接构 amd64（Dockerfile 里没有 RUN，不依赖 QEMU 执行）
```

有 buildx 多平台 builder 且想放进 registry 时：`docker buildx build --platform linux/amd64,linux/arm64 -t <你的仓库>/ugreen-emby-adapter:1.0.0 --push .`。

> 说明：本 tar 内是两个独立 tag 的镜像（docker-archive 不支持 manifest list），`docker load` 后按平台选 tag 即可；若需要单一 multi-arch manifest 请推到自己的 registry（buildx 自动生成）。
