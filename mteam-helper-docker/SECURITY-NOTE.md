# 安全/扫描说明

记录最近对 `spellyaohui/mteam-helper` Docker 镜像的加固与扫描情况。

## 时间线
- 2026-12-09：发布 `2.0.16`。种子下载允许跟随站点跳转到 `halomt.com` 的文件节点，刷流可以拿到种子文件并推给下载器。
- 2026-12-09：发布 `2.0.15`。修复容器启动时路由模块盖住配置、读不到监听地址的问题。
- 2026-12-06：发布 `2.0.14`。做种达标删除会听从总开关，识别 Transmission 标签，并在真正发出删除前用最新设置再判一次。
- 2026-12-05：发布 `2.0.13`。推送前按保存路径检查磁盘剩余，删种前复核保留标签，并增加做种达标删除、多维统计和统一主题。
- 2026-12-05：发布 `2.0.12`。动态删种的容量阈值和剩余容量与页面说明对齐。
- 2026-12-05：发布 `2.0.11`。动态删种改为按种子总体积计算，并且只删除本程序按规则推送的种子。
- 2026-12-05：发布 `2.0.10`，包含 qBittorrent 会话复用与自动删种保护，并推送 `2.0.10` 与 `latest`。
- 2026-01-27：在 Dockerfile 固定 `wheel==0.46.2`，修复 CVE-2026-24049。
- 2026-01-27：将 `python-multipart` 升级到 0.0.22 并强制安装，修复 CVE-2026-24486。
- 2026-01-27：新增根级 `.dockerignore`，排除本地 venv/data 出构建上下文，重建并推送镜像。

## 当前镜像标签
- `spellyaohui/mteam-helper:2.0.16`
- `spellyaohui/mteam-helper:latest`

> 构建并推送后请更新下方 digest。

两个标签当前指向的 digest：
```
sha256:68afa71744d473c76bc5a92041795dee41a1917adb37d09bfb45222654e2dff3
```

## 尚存漏洞
- Debian 基础镜像 glibc CVE-2026-0861（HIGH）。上游暂无修复版，需等待 Debian/`python:3.11-slim` 发布补丁后重建。

## 扫描命令（本地，Docker 方式 Trivy）
- 清理扫描缓存：
```
docker run --rm -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy clean --scan-cache
```
- 仅扫 HIGH/CRITICAL：
```
docker run --rm -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy image --no-progress --scanners vuln --severity HIGH,CRITICAL spellyaohui/mteam-helper:2.0.4
```

## 构建/推送步骤
- 从仓库根目录构建（带 dockerignore，且无缓存）：
```
docker build --no-cache -f mteam-helper-docker/Dockerfile -t spellyaohui/mteam-helper:2.0.4 .
```
- 打 latest 标签：
```
docker tag spellyaohui/mteam-helper:2.0.4 spellyaohui/mteam-helper:latest
```
- 推送：
```
docker push spellyaohui/mteam-helper:2.0.4
docker push spellyaohui/mteam-helper:latest
```

## Dockerfile 加固要点
- 固定 wheel 到 0.46.2。
- 在安装依赖后强制 `python-multipart==0.0.22`。
- pip 使用清华镜像加速。

## dockerignore 说明
- 根 `.dockerignore` 排除：venv/.venv、**/__pycache__、data、node_modules、dist/build 产物、env 文件、日志，避免把本地 venv 旧依赖打进镜像。

## 后续动作
- 关注 Debian/`python:3.11-slim` 的 glibc 修复，发布后重建并推送。
- 重建后再次运行上述 Trivy 命令确认 glibc CVE 是否清除。
