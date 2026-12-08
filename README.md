# 书漫下载器（CB-downloader）

一个跑在 Docker 里的网页版书漫下载器。填入 ID / 链接 / 关键词，后台自动排队下载，成品按站点分目录保存。支持三个站点：

| 站点 | 输入 | 输出 | 说明 |
|---|---|---|---|
| **JM 禁漫** | 本子 ID / 章节 ID，多个用逗号或空格分隔 | 标准 `.cbz` | 保留多章节目录结构 |
| **KMoe**（koz.moe 等） | 详情页链接或书号 | 标准 `.cbz` | 下载 EPUB 后按阅读顺序解包图片重组，每部作品单独一个文件夹 |
| **Z-Library** | 简单搜索 / 书籍链接 / `id/hash` | **原始格式** `.epub` `.pdf` `.mobi` 等 | 不转 CBZ，保留原始排版 |

任务支持**串行队列**：前一个在下载时也能继续提交后面的，按 FIFO 顺序执行，排队中的任务可以取消。后端空闲后自动休眠（只留约 20MB 守护进程），首次访问自动唤醒。

---

## 一、快速部署

### 极空间 NAS（图形界面）

1. 在极空间文件管理器里新建目录，例如 `/volume1/docker/CB-downloader`；
2. 把本仓库的文件上传进去（`.gitignore` 里列出的内容不用传）；
3. 确认目录下有 `docker-compose.yml`、`Dockerfile`、`requirements.txt` 和 `app/` 文件夹；
4. Docker → 项目 / Compose → 新建，项目路径选刚才的目录，启动；
5. 浏览器打开 `http://极空间IP:18080`。

> 本镜像是**本地构建型**（`build: .`），不是从 Docker Hub 拉取。更新代码后需要重新构建镜像并重建容器，只重启容器不会生效。

### 通用 Docker / Linux

```bash
git clone https://github.com/nzLU/CB-downloader.git
cd CB-downloader
docker compose up -d --build
```

访问 `http://服务器IP:18080`。

### 从 Docker Hub 拉取（推荐，不用上传源码）

镜像已发布到 Docker Hub，部署时只需一个 compose 文件，不用把源码传到 NAS：

```bash
mkdir -p CB-downloader && cd CB-downloader
curl -O https://raw.githubusercontent.com/nzLU/CB-downloader/main/docker-compose.hub.yml
docker compose -f docker-compose.hub.yml up -d
```

国内拉取慢的话，用下面的「镜像加速」方案，或者把 compose 里的 `image` 换成加速地址：

```yaml
image: docker.xuanyuan.me/3thousandboat/cb-downloader:latest
```

也支持多架构（`linux/amd64` / `linux/arm64`），极空间、群晖、飞牛等 NAS 都能拉。

### 容器参数速查

如果不用 compose、手动创建容器，参数如下：

| 项 | 值 |
|---|---|
| 端口 | `18080:8000` |
| 挂载 | `./downloads:/app/downloads`，另外三个成品目录见下节 |
| 容器名 | `CB-downloader` |
| 重启策略 | `unless-stopped` |
| 内存限制 | `1g` |
| 时区 | `Asia/Shanghai` |

---

## 二、三个成品目录分别指定

`downloads/` 用来存账号库和临时工作区，**不要删除**。三个站点的成品目录通过 `.env` 单独指定宿主机路径：

```env
JM_OUTPUT_DIR=/volume1/docker/CB-downloader/output/jm
KMOE_OUTPUT_DIR=/volume1/docker/CB-downloader/output/kmoe
ZLIB_OUTPUT_DIR=/volume1/docker/CB-downloader/books/zlib
```

规则：

- `.env` 里写**宿主机的真实路径**；
- 容器里固定映射到 `/data/jm`、`/data/kmoe`、`/data/zlib`，不要改右边；
- 不填则默认都在 `./downloads/output` 下（Z-Library 默认在 `./downloads/output/zlib`）；
- 三个目录可以指向不同硬盘，也可以共用同一个。

---

## 三、账号与安全

在网页「账号管理」里选择站点、输入一次账号密码即可，之后自动记住并脱敏展示。支持多个账号切换。

- 凭证保存在 `downloads/.accounts.json`，文件权限 `0600`，**不会进入 Git 仓库**；
- 密码登录成功后会记录会话 Cookie，Cookie 失效时会用保存的密码自动重登；
- JM 支持账号密码或 Cookie；Z-Library 支持邮箱密码或包含 `remix_userid` / `remix_userkey` 的 Cookie；
- 也支持在 compose 里用 `JM_USERNAME` / `JM_PASSWORD` / `JM_COOKIES` 预置，网页保存的值优先。

额度提醒：

- **KMoe**：账号有下载额度，每月 **29 日 0 点（北京时间）**刷新；
- **Z-Library**：按账号等级有每日下载上限，搜索和下载前可以在网页里查到剩余额度。

---

## 四、Z-Library 域名说明

Z-Library 的镜像域名**频繁变动**，且官方 `/eapi/info/domains` 公布的域名里有一部分实际不可用、而好用的域名又未必在官方列表里。因此本项目：

1. 内置一份由开源项目实测维护的域名白名单，默认优先使用国内可直连的 `zlib.bz`；
2. 启动时从官方接口动态拉取最新域名并缓存 1 小时，自动合并进候选；
3. 网页 Z-Library 面板点「**检测网关**」可一键查看哪些域名可达；会跳转到陌生域名的钓鱼站会被自动识别并跳过，避免凭证泄露；
4. 全部失效时，**不用改代码**，在项目目录的 `.env` 里手动指定即可：

   ```env
   ZLIB_API_HOSTS=z-lib.gd,z-lib.gl
   ```

   多个域名用逗号分隔；改完重建容器生效。必要时也可以用 `ZLIB_DISCOVERY_HOSTS` 改域名发现入口、`ZLIB_DOMAIN` 改内容域名。

如果所在网络确实访问不了任何 Z-Library 域名，可以给容器配代理：

```env
HTTP_PROXY=http://代理地址:端口
HTTPS_PROXY=http://代理地址:端口
```

---

## 五、Docker Hub 国内加速

Docker Hub 在国内直连慢是常态，两个方案任选其一（**只影响拉取镜像，不影响使用**）：

**方案 A：给 Docker 配镜像加速（推荐）**

在极空间 Docker 设置里找到「镜像加速 / registry-mirrors」，填入：

```text
https://docker.xuanyuan.me
```

保存后重启 Docker 服务。这是国内仍在维护的合规加速源，支持群晖、极空间、飞牛、威联通等 NAS。免费版可能限速，追求稳定可以用它的专业版专属域名。

其他源现状（2026-12）：

- 网易云 `hub-mirror.c.163.com`：**已停用**，别再配置；
- 阿里云 `xxx.mirror.aliyuncs.com`：只在本账号 ECS 有效，且已停止同步最新镜像；
- 腾讯云 `mirror.ccs.tencentyun.com`：只在腾讯云内网有效。

**方案 B：直接用加速域名拉镜像**

不改 Docker 设置，只把 compose 里的 `image` 换成：

```yaml
image: docker.xuanyuan.me/3thousandboat/cb-downloader:latest
```

> 注意：轩辕镜像这类第三方加速源只做缓存，镜像内容由本仓库构建。**如果你对第三方源有顾虑**，最稳妥的还是本地 `build: .` 构建（用 `docker-compose.yml`，配合 GitHub 上下载源码）。

**关于推送**：镜像由 GitHub Actions 在境外服务器构建并推送，你本地和 NAS 都不需要梯子，也不需要 Docker Hub 账号登录。

---

## 六、其他配置

`.env` 里可选：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `IDLE_TIMEOUT_MINUTES` | `5` | 空闲多少分钟后停掉后端省内存；`0` 表示不休眠 |
| `HTTP_PROXY` / `HTTPS_PROXY` | 空 | 容器出口代理 |
| `ZLIB_API_HOSTS` | 空 | 手动指定 Z-Library 网关，逗号分隔 |

网页「下载记录」按任务显示历史：一次任务算一条（比如下载一部漫画的 20 卷只显示一条，点开可看全部 20 个文件的路径），含时间、站点、文件数、大小和保存路径。记录自动存在 `downloads/.history.json`，容器重建也不丢；每条可单独删除，也可一键清空（只删记录，不动已下载的文件）。

---

## 七、项目结构

```
CB-downloader/
├── app/
│   ├── main.py            # FastAPI 后端、任务队列、进度、记录接口
│   ├── supervisor.py      # 轻量守护进程：空闲休眠 / 访问唤醒
│   ├── accounts.py        # 多站点账号库（脱敏展示）
│   ├── history.py         # 下载历史（按任务聚合，持久化）
│   ├── kmoe_adapter.py    # KMoe：登录 / 卷列表 / EPUB → CBZ
│   ├── zlib_adapter.py    # Z-Library：搜索 / 下载 / 域名发现与自检
│   ├── static/index.html  # 单页 Web UI
│   └── __init__.py
├── Dockerfile
├── docker-compose.yml          # 本地构建版
├── docker-compose.hub.yml      # 从 Docker Hub 拉镜像版
├── .github/workflows/
│   └── docker-publish.yml      # 自动构建并推送镜像
├── requirements.txt
├── LICENSE
└── README.md
```

---

## 八、开源致谢

本项目站在以下开源项目的肩膀上，特此感谢（以下项目均为 MIT 许可证）：

- **[JMComic-Crawler-Python](https://github.com/hect0x7/JMComic-Crawler-Python)** — JM 站点下载核心，Copyright (c) 2023 hect0x7
- **[kmoe](https://pypi.org/project/kmoe/)** — KMoe 站点 EPUB 下载
- **[heartleo/zlib](https://github.com/heartleo/zlib)** — Z-Library 镜像白名单的实测维护与 `doctor` 探测思路，Copyright (c) 2026 heartleo
- **[naecoo/zlibrary-cli](https://github.com/naecoo/zlibrary-cli)** — Z-Library `/eapi` 接口结构与会话机制的参考，Copyright (c) 2026 zlibrary-cli contributors
- **FastAPI**、**uvicorn**、**httpx**、**Pillow**、**selectolax** — 后端框架与解析依赖

本项目自身代码采用 [MIT 许可证](LICENSE)。

---

## 九、免责声明

本项目仅供个人学习与研究使用，请遵守所在地区的法律法规，仅下载你有权获取的内容。项目不提供任何绕过付费、验证码或风控的功能，也不对第三方站点的可用性、内容或账号安全负责。使用第三方站点服务产生的后果由使用者自行承担。
