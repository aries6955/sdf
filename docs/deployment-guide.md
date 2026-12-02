# 部署手册

只有一种部署形态:单机 Docker Compose,镜像来自 GHCR,数据落宿主的 `data/` 目录。
完整的 R2 开通步骤在 `README.md` 的「异地备份」,这里只写运维要动的东西。

## 入口与端口

- 公网入口:`http://<服务器IP>:8536/login`(健康检查就用这个路径)
- 端口真源只有一个:`docker-compose.yml` 的 `ports: "8536:8536"`。换端口只改这里,
  再改健康检查里的同一个数字。
- 容器内:`uvicorn --host 0.0.0.0 --port 8536`(见 `Dockerfile` 的 `CMD`),数据卷 `/data`。

## 服务器目录

```
/root/sdf/
  docker-compose.yml      部署定义(端口、卷、env_file)
  .env                    密码与 R2 密钥,权限 600
  data/                   data.sqlite3 与 backups/
  offsite_backup.sh       cron 入口,转发到容器内的 app.offsite
  sdf-backup.log          异地备份日志
```

## .env 里要填的键

| 键 | 必填 | 说明 |
|---|---|---|
| `SDF_PASSWORD` | 是 | 登录密码。不填时应用回落到 `admin123`,公开部署前必须改 |
| `SDF_SUPER_PASSWORD` | 否 | 忘密恢复入口,设了就是一条后门,用长随机串 |
| `SDF_R2_ACCOUNT_ID` / `SDF_R2_ACCESS_KEY_ID` / `SDF_R2_SECRET_ACCESS_KEY` / `SDF_R2_BUCKET` | 否 | 四项缺任一项就跳过异地备份,退出码 0 |
| `SDF_KEEP_DAYS` | 否 | R2 里保留天数,默认 30 |

改完 `.env` 要 `docker compose up -d` 才生效(容器重建,`data/` 不受影响)。

## 首次部署与升级

```bash
mkdir -p /root/sdf && cd /root/sdf
cp /path/to/docker-compose.yml .
cp /path/to/.env.example .env && chmod 600 .env && vi .env
cp /path/to/scripts/offsite_backup.sh . && chmod +x offsite_backup.sh
docker compose up -d
```

升级:`docker compose pull && docker compose up -d`。回滚:把 `docker-compose.yml` 的 image
改成上一个 digest,再 `docker compose up -d`;若数据也被写坏,用 `data/backups/` 里的快照
在 `/init` 页面恢复。

`offsite_backup.sh` 必须是 LF 换行;传上去后执行 `sed -i 's/\r//' offsite_backup.sh`。

## 上线五步检查

在服务器上依次执行,任何一步不符就停:

```bash
docker compose ps                        # 1. State 是 running,RestartCount 不再增长
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8536/login    # 2. 200
curl -s -o /dev/null -w '%{http_code}\n' https://<域名>/login           # 3. 经反代 200
docker compose port sdf 8536             # 4. 只出现 8536;没有 5432/6379
docker compose logs --tail 50 sdf        # 5. 末尾没有 Traceback
```

第 2、3 步的预期状态码都是 `200`;反代若转发错 `Host`,第 3 步仍是 200,但写操作会 403,
所以要再登录后保存一次任意表单确认拿到 303。

## 备份与恢复

- 应用内备份落在数据卷的 `backups/`,和库同盘:整机丢了会一起没,只防误操作。
- 清空数据会自动留一份 `清空前自动备份.sqlite3`;手动备份在 `/init` 页面。
- 异地:宿主 cron 每天调 `offsite_backup.sh`,快照先过 `PRAGMA integrity_check` 才上传,
  传完删掉本地临时文件,R2 上按 `SDF_KEEP_DAYS` 清理。cron 用宿主时区。
- 恢复会整库覆盖,且恢复后录入的数据会丢:先确认,再在 `/init` 页面选快照恢复。
  恢复前应用会自动留一份 `恢复前-<时间>.sqlite3`。
- 每季度做一次恢复演练:从 R2 取最新快照,本地起一次 `uv run uvicorn` 核对台账。

## 故障排查

- 所有人都被踢回登录页:登录态在进程内存,容器重启必然发生,重新登录即可。
- 页面没更新:HTML 是 `no-store`,应当立刻生效;`/static/` 缓存 7 天,按 ETag 失效,
  改了 CSS 看不到效果先清浏览器缓存,再看 `/tmp/sdf-server.log` 有没有 reload 失败。
- 保存表单报「跨站请求已拒绝」:反代没转发 `Host`(或 `X-Forwarded-Host`),补齐即可。
- PDF 里中文变空缺:镜像缺中文字体,确认装了 `fonts-wqy-zenhei`,或用 `SDF_PDF_FONT`
  指向一个存在的 CJK 字体文件。
- 恢复失败提示「备份文件已损坏」:快照没过 `integrity_check`,换一份更早的,
  不要拿损坏文件强推。

## 待决定的两个缺口

- `docker-compose.yml` 把 8536 直接映射到 `0.0.0.0`,公网可直连。若不再需要裸端口访问,
  应改成 `127.0.0.1:8536:8536` 并只经反代。这一轮没有改动已在服务的端口。
- 未设 `SDF_PASSWORD` 时应用用 `admin123` 照常启动,不拒绝启动。是否改成缺键即退出,
  属于行为变更,待确认后单独做。
