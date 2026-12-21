# 项目协作约定

## Git 远程访问

- Git 拉取和推送使用 SSH，不使用 HTTPS，也不要自动回退到 HTTPS。
- 本项目的 `origin` 地址为 `git@github.com:axiaoqi/mynote.git`。
- 使用用户已有的 SSH 配置和凭据，不改写密钥、不关闭主机身份校验。
- 若 SSH 认证失败，说明实际错误并检查配置，不发起 HTTPS 登录流程。

## 部署

- 群晖通过 Container Manager 部署，用户不使用 SSH。`docker-compose.yml` 把程序文件（`mynote`、`static`、`templates`、`app.py`、`wsgi.py`）只读映射进容器，平时更新只需 `git pull` 后重启容器。
- 修改 `requirements.txt` 或 `Dockerfile` 时需要重新构建镜像，必须在 CHANGELOG 中注明“需要重新构建”。
- 新增需要部署的程序文件或目录时，同步更新 `docker-compose.yml` 中的映射，否则容器里仍是构建时的旧副本。
