# eruinserver 포털 (tailnet 전용)

**https://eruinserver.your-tailnet.ts.net/** — eruinserver 서비스 상태(로컬 확인) + 바로가기 + 예약 작업. 헤더 오른쪽 `miniserver ↗`로 miniserver 제어 페이지와 오간다(반대쪽도 같은 자리·모양).

| 주소 | 대상 | 비고 |
| --- | --- | --- |
| `/` | 포털 `127.0.0.1:8770` (`server.py`, 사용자 유닛 `eruin-portal.service`) | `Tailscale-User-Login` 본인만 |
| `:8443` | VTuber `127.0.0.1:12393` | 앱이 꺼져 있으면 502 |
| `:8444` | Agent Exchange(multiagent-viz) `127.0.0.1:8899` | 앱에 tailnet 허용 목록 추가(아래) |
| `:8445` | Pelican `192.168.0.3:8090` | ⚠️ 패널이 `APP_URL` 호스트에만 응답 → tailnet에선 빈 페이지 |

앱은 하위 경로(`/vtuber`)가 아니라 **포트**로 붙인다. 앱이 `/static/...` 같은 루트 경로를 쓰기 때문에 하위 경로에선 깨진다.

## 예약 작업 화면
- **Hermes cron**: `~/.hermes/cron/jobs.json` (iCampus 작업 포함). 프롬프트는 내보내지 않고, 오류는 400자, 최근 출력은 64KB까지.
- **systemd 사용자 타이머**: `systemctl --user list-timers` + 서비스 마지막 결과. OS 잡타이머(ubuntu-insights 등)는 제외.
- **crontab**: `crontab -l`. 유닛에 `NoNewPrivileges`를 두지 않는다(setgid `crontab`이 막힘).

## Agent Exchange 허용 목록
앱은 원래 Host가 localhost일 때만 응답한다(DNS 리바인딩 방지). `multiagent-viz/server.py`의 `tailnet_host()`가
`AGENT_EXCHANGE_TAILNET_HOSTS` + `AGENT_EXCHANGE_TAILNET_LOGINS`가 모두 맞을 때만 추가로 허용하고, POST Origin은 `https://<그 호스트>`만 더 받는다.
설정: `~/.config/systemd/user/agent-exchange.service.d/50-tailnet.conf` (사본 `agent-exchange-50-tailnet.conf`).

## serve 설정 (root 필요)
```bash
sudo tailscale serve --bg --https=443  http://127.0.0.1:8770
sudo tailscale serve --bg --https=8443 http://127.0.0.1:12393
sudo tailscale serve --bg --https=8444 http://127.0.0.1:8899
sudo tailscale serve --bg --https=8445 http://192.168.0.3:8090
tailscale serve status
```
.3의 공개 사이트 전달기(nginx)는 `192.168.0.3:80/443`에만 바인딩돼 있어 tailnet 443과 겹치지 않는다.

## 운영
```bash
systemctl --user status eruin-portal agent-exchange
python3 -B -m unittest -v test_server
```

## 켜기 · 끄기 (12/8)
`/api/units` (GET 상태) · `POST /api/units/<id>` `{"action":"start|stop|restart"}`. 허용 목록은 `server.py`의 `UNITS`:
VTuber는 켜기/끄기/재시작, KingoGPT·음성 GPU는 Hermes가 쓰므로 **재시작만**. `systemctl --user --no-block`으로 실행하고
화면이 3초마다 상태를 다시 읽는다. CSRF: `X-Control: 1` + JSON + `Sec-Fetch-Site: same-origin`(miniserver 제어 페이지와 같은 규칙).
부팅 자동 시작(enable) 여부는 바꾸지 않는다.

## Claude Remote Control 켜기 · 끄기 (12/11)
`UNITS['claude']` → 사용자 유닛 `claude-remote-control.service` (사본 `claude-remote-control.service`, `~/.config/systemd/user/`에 설치).
`~`에서 `claude remote-control --name eruinserver` 실행. 켜기/끄기/재시작. **끄면 그 유닛이 띄운 원격 세션도 같이 끝난다**(KillMode=control-group).
- 한 폴더는 Remote Control 하나만 serve 가능. 터미널에서 따로 띄운 `claude remote-control`이 있으면 유닛은 "already served"로
  종료 → 30초마다 재시도. 포털이 `pgrep`으로 그런 프로세스를 찾아 ⚠️로 알려준다(포털은 그 프로세스를 끄지 않는다).
- 부팅 자동 시작은 기본 꺼짐. 원하면 `systemctl --user enable claude-remote-control`.
