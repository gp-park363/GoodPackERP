# 바로채널 ERP 링크 로그인 연동 가이드

2026-12-22 · 코드는 [src/app/routers/sso.py](src/app/routers/sso.py), [src/app/services/sso.py](src/app/services/sso.py)

ERP에 로그인한 사람이 버튼 하나로 바로채널에 들어오게 하는 방법이다. ERP 서버가 그 사람의 이메일로 링크를 서명하면, 바로채널은 비밀번호를 묻지 않고 들인다. ERP 개발자와 바로채널 운영자를 위한 문서다.

## 1. 흐름

```mermaid
sequenceDiagram
  participant U as 사용자 브라우저
  participant E as ERP 서버
  participant B as 바로채널
  U->>E: "바로채널" 버튼 클릭
  E->>E: 로그인한 사람의 이메일로 링크 서명
  E-->>U: 302 → 바로채널 /sso/erp?...
  U->>B: GET /sso/erp?email&ts&nonce&next&sig
  alt 전에 로그인한 적 있음
    B-->>U: 로그인하고 next로 이동
  else 처음 들어옴
    B-->>U: 비밀번호 정하기 화면
    U->>B: 새 비밀번호
    B-->>U: 로그인하고 next로 이동
  end
```

- **처음 들어온 사람**은 비밀번호부터 정한다. 관리자가 정해 준 초기 비밀번호를 본인만 아는 비밀번호로 바꾸게 해서, ERP 없이 휴대폰 등에서 이메일과 비밀번호로 로그인할 수 있게 한다. 정하기 전에는 바로채널에 들어가지 못하고, 다른 화면으로 가면 ERP 링크를 다시 눌러야 한다. 비밀번호를 정하면 초기 비밀번호로 열려 있던 다른 기기의 로그인은 끊긴다.
- "처음"은 바로채널에 한 번도 로그인한 적이 없다는 뜻이다. 이메일과 비밀번호로 먼저 로그인한 사람은 비밀번호를 다시 정하지 않는다.
- 기능을 넣기 전부터 쓰던 사람은 채널 목록을 본 적이 있으면 로그인한 적이 있는 것으로 친다.
- 그 브라우저에 다른 사람이 바로채널에 로그인해 있었다면 그 로그인은 끝난다.
- 시스템 관리자 계정은 이 링크로 들어올 수 없다. 원래 로그인 화면에서 PIN으로 들어온다.

## 2. 바로채널 쪽 준비 (운영자)

1. 키를 만든다: `python -c "import secrets; print(secrets.token_hex(32))"`
2. 바로채널 `.env`에 넣고 서버를 다시 시작한다: `BARO_ERP_SSO_SECRET=만든값`
3. 같은 키를 ERP 담당자에게 안전한 경로로 전한다. 메일이나 메신저에 평문으로 남기지 않는다.
4. ERP의 사용자 이메일과 바로채널 사용자 이메일이 같아야 한다. 대소문자는 가리지 않는다.

키를 비우면 기능이 꺼진다. 키를 바꾸면 그 전 키로 만든 링크는 바로 거절된다.

## 3. 링크 만들기 (ERP 개발자)

```
GET https://{바로채널 주소}/sso/erp?email=…&ts=…&nonce=…&next=…&sig=…
```

| 값 | 내용 |
| --- | --- |
| `email` | ERP에 지금 로그인한 사람의 이메일 |
| `ts` | 링크를 만든 시각(유닉스 초). 바로채널 시각과 **60초** 넘게 차이 나면 거절한다 |
| `nonce` | 링크마다 다른 무작위 값. 영문, 숫자, `_ -` 16~64자. 같은 값은 한 번만 받는다 |
| `next` | 로그인한 뒤 열 바로채널 안의 경로. 예: `/more`. 비우면 첫 화면. 다른 사이트 주소는 첫 화면으로 바뀐다 |
| `sig` | HMAC-SHA256(키, `"{ts}.{nonce}.{email}.{next}"`)의 16진수 소문자. `next`가 없으면 빈 문자열로 넣는다(끝이 `.`로 끝난다) |

서명은 URL 인코딩하기 **전의** 값으로 만든다.

**링크는 버튼을 누른 그때 서버에서 만든다.** 화면을 그릴 때 미리 만들어 두면 1분 뒤에는 쓸 수 없다. ERP에 `/go/barochannel` 같은 주소를 두고, 거기서 링크를 만들어 302로 보내는 방식을 권한다. 키는 ERP 서버에만 두고 브라우저 스크립트에 넣지 않는다. 키를 아는 사람은 누구로든 들어올 수 있다.

Python

```python
import hashlib, hmac, secrets, time
from urllib.parse import urlencode


def barochannel_link(base: str, secret: str, email: str, next_path: str = "") -> str:
    ts = str(int(time.time()))
    nonce = secrets.token_urlsafe(24)
    message = f"{ts}.{nonce}.{email}.{next_path}".encode()
    sig = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    query = {"email": email, "ts": ts, "nonce": nonce, "next": next_path, "sig": sig}
    return f"{base}/sso/erp?{urlencode(query)}"
```

Java

```java
String ts = Long.toString(Instant.now().getEpochSecond());
byte[] random = new byte[24];
new SecureRandom().nextBytes(random);
String nonce = Base64.getUrlEncoder().withoutPadding().encodeToString(random);

Mac mac = Mac.getInstance("HmacSHA256");
mac.init(new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
String message = ts + "." + nonce + "." + email + "." + nextPath;
String sig = HexFormat.of().formatHex(mac.doFinal(message.getBytes(StandardCharsets.UTF_8)));

String url = base + "/sso/erp"
    + "?email=" + URLEncoder.encode(email, StandardCharsets.UTF_8)
    + "&ts=" + ts
    + "&nonce=" + nonce
    + "&next=" + URLEncoder.encode(nextPath, StandardCharsets.UTF_8)
    + "&sig=" + sig;
response.sendRedirect(url);
```

## 4. 거절될 때

| 화면 문구 | 까닭 | 할 일 |
| --- | --- | --- |
| 링크가 맞지 않거나 시간이 지났습니다 | 서명이 틀렸거나 60초가 지났다 | 키와 서명할 문자열을 확인한다. 두 서버의 시각을 맞춘다(NTP) |
| 이미 쓴 링크입니다 | 같은 `nonce`가 다시 왔다(뒤로 가기, 새로고침) | ERP에서 다시 누른다 |
| 바로채널에서 쓸 수 있는 계정이 아닙니다 | 이메일이 없거나, 비활성이거나, 시스템 관리자다 | 바로채널 관리자가 계정을 등록하거나 이메일을 맞춘다 |
| ERP 로그인을 쓰지 않습니다 | `BARO_ERP_SSO_SECRET`이 비어 있다 | 2절 |

로그인은 감사 기록에 "ERP 링크 로그인", 처음 들어와 비밀번호를 정한 것은 "ERP 링크 첫 로그인(비밀번호 지정)"으로 남는다.
