# Plan: Goldbet 라이브 배당 수집

## 목적

[goldbet.it](https://www.goldbet.it/) 라이브 보드에서 축구, 농구, 테니스 경기의 공개 배당을 읽어 `BetburgerInfo`로 만들고, 기존 `FeedServer`로 보낸다.

대상은 사이트가 이미 화면에 보여주는 라이브 배당이다. 로그인, 배팅 슬립, 계정 동작은 범위 밖이다.

확인 기준:

- 라이브 허브 `https://www.goldbet.it/scommesse/live/tutti-gli-eventi/` 가 실제로 열린다
- 축구, 농구, 테니스 진행 중 경기가 각각 한 경기 이상 잡힌다
- 같은 경기의 화면 배당과 전송 JSON의 소수 배당이 같다
- 잠긴 선택지와 종료 경기는 다음 주기에 빠진다

관련해서 이미 있는 코드:

- `BetburgerServer/Controller/GameServer.cs` — Betburger 아비트리지 중 북메이커 이름에 goldbet이 있으면 `_goldbetInfo`로 모아 `FeedServer`에 방송한다. 이것은 사이트 수집이 아니다
- `BetburgerServer/Controller/CDPController.cs` — Chrome 세션
- `Protocol/BetburgerInfo.cs` — 피드 한 줄
- `GameServer`의 `OddsFlowScanner`, `TipstrrScraper` — `scrap_thread()`로 붙는 수집기 자리

이 플랜은 그 아비트리지 필터를 바꾸지 않는다. 사이트 보드를 따로 읽는 수집기다.

---

## 확인된 사실

Goldbet은 공개 배당 API를 문서화하지 않는다. 라이브 화면은 SPA이고, 경기 주소는 쿼리로 종목과 이벤트를 가리킨다.

| 관찰 | 값 |
|---|---|
| 라이브 허브 | `/scommesse/live/tutti-gli-eventi/` |
| 프리매치 예 | `/scommesse/sport/calcio/...?did=1&eid=1659487&nid=3040` |
| 테니스 예 | `/scommesse/sport/tennis/...?did=5&eid=1101101&nid=420395` |
| `did` | 종목. 축구 `1`, 테니스 `5`. 농구 번호는 메뉴에서 읽기 전에는 넣지 않는다 |
| `eid` | 이벤트 |
| `nid` | 내비 노드 |

이 환경에서 `https://www.goldbet.it/` 는 Akamai `Access Denied` (edgesuite) 로 막힌다. 데이터센터에서 `HttpClient`로 HTML을 당기는 방식은 1단계가 될 수 없다. 수집의 첫 동작은 사이트가 열리는 Chrome에서, 그 페이지가 이미 받는 JSON 또는 WebSocket을 기록하는 것이다.

가상 경기(Goldbet League, 레이싱, `/scommesse/live/scanbet`)는 넣지 않는다.

---

## 수집 한 줄

세 종목의 진행 중 경기만 본다.

1. **보드.** 라이브 허브에서 종목별 경기 목록. 팀, 리그, 스코어, 시계, 이벤트 id.
2. **마켓.** 그 경기가 연 메인 라인. 선택지 하나당 배당 하나.
3. **피드.** 바뀐 스냅샷을 `BetburgerInfo` 리스트로 `FeedServer`에 보낸다.

프리매치, 선수 프로프, 코너, 카드는 나중에 같은 파서로 넓힌다. 1차 범위는 아래 메인 라인이다.

| 종목 | `sport` | 1차 마켓 |
|---|---|---|
| 축구 | `Soccer` | 1X2, 더블 찬스, 기준 언오버, 양팀 득점, 아시안 핸디캡이 열려 있으면 그 라인 |
| 농구 | `Basketball` | 머니라인, 스프레드, 토탈. 쿼터 라인이 같은 응답에 있으면 함께 |
| 테니스 | `Tennis` | 매치 승자, 현재 세트 승자, 게임 핸디캡, 게임 토탈 |

잠금, 배당 `1.00`, 판매 중지 플래그가 있는 선택지는 버린다.

---

## 접속

수집 프로세스는 기존 `CDPController`와 같은 Chrome 프로필 하나를 연다.

- 시작 URL은 라이브 허브다
- 언어는 이탈리아어 페이지 그대로 받는다. 표시 이름은 이탈리아어일 수 있고, 마켓 코드는 우리가 붙인다
- 프로필은 재사용한다. 사이트가 세션 쿠키를 요구하면 그 쿠키는 이 브라우저 안에만 둔다
- 서버 IP에서 허브가 열리지 않으면 Chrome은 사이트가 열리는 쪽에서 띄운다. 파서는 그 세션이 받은 응답만 본다

발견이 끝나기 전에는 엔드포인트 문자열을 코드에 고정하지 않는다. 1차 산출물은 네트워크 로그다.

기록할 것:

- 라이브 허브 첫 로드의 XHR, fetch, WebSocket URL
- 축구, 농구, 테니스 탭을 눌렀을 때 추가되는 요청
- 경기 하나를 열었을 때 마켓 전체가 오는 요청과, 종목 탭 하나에 메인이 이미 들어 있는 요청 중 어느 쪽인지
- 갱신 방식. 폴링이면 페이지가 쓰는 간격, 소켓이면 메시지 한 건이 스냅샷인지 델타인지

그 로그에서 고르는 요청은 두 개다.

1. 종목별 진행 중 경기 목록
2. 그 경기들의 메인 마켓. 종목 응답에 메인이 있으면 경기 상세는 열지 않는다

페이지가 2–5초마다 같은 JSON을 다시 받으면 수집기도 그 간격을 따른다. 페이지보다 짧게 당기지 않는다.

---

## 도메인

한 선택지가 `BetburgerInfo` 한 줄이다.

| 필드 | 값 |
|---|---|
| `bookmaker` | `goldbet` |
| `opbookmaker` | `goldbet-live` |
| `kind` | 새 값. `Type_1` 아비트리지와 섞지 않는다 |
| `sport` | `Soccer`, `Basketball`, `Tennis` |
| `league` | 대회명 |
| `homeTeam`, `awayTeam` | 보드의 두 이름. 테니스는 선수 |
| `eventTitle` | `home vs away` |
| `outcome` | 선택지 이름. 예: `1`, `X`, `2`, `Over 2.5`, `Home -1.5` |
| `odds` | 유럽 소수 배당 |
| `period` | `FT`, `1H`, `Q1`, `Set 2` 처럼 마켓이 속한 구간 |
| `started` | 경기 시작 |
| `updated` | 이 배당을 받은 시각 |
| `league` 옆 스코어 | `extra` JSON |
| `raw_id` | `eid` |
| `eventUrl` | 그 경기의 사이트 주소. `did`, `eid`, `nid`를 유지 |
| `direct_link` | `did`, `eid`, 마켓 id, 선택지 id |
| `isLive` | 쓰지 않는다. 이 필드는 배팅 실패 표시로 이미 쓰인다 |

`extra` 예:

```json
{
  "did": 1,
  "eid": 1659487,
  "nid": 3040,
  "market": "1X2",
  "line": null,
  "score": "1-0",
  "clock": "23:10",
  "suspended": false
}
```

같은 `eid + market + line + outcome` 이 키다. 배당이 같으면 다시 보내지 않는다. 경기가 목록에서 사라지거나 선택지가 잠기면 그 키를 제거한 스냅샷을 보낸다.

이탈리아어 마켓 라벨은 코드로 접는다. 1차 표는 발견 단계에서 화면 라벨을 보고 채운다. 모르는 라벨은 드롭하고 로그에 라벨만 남긴다. 추측해서 `1X2`로 넣지 않는다.

---

## 서버에 붙이는 자리

새 클래스 `GoldbetLiveScraper`.

- `scrap_thread()` 로 `GameServer` 태스크 목록에 넣는다. `OddsFlowScanner`와 같은 자리다
- 설정 스위치가 켜져 있을 때만 시작한다
- 한 주기 결과를 `List<BetburgerInfo>`로 직렬화해 `FeedServer.Instance.Broadcast` 한다
- `GameServer`의 goldbet 아비트리지 분기(`opbookmaker = "Betburger"`)에는 넣지 않는다. 그 목록은 Betburger가 준 아비트리지이고, 이 목록은 보드 원문이다
- 클라이언트가 `bookmaker == "goldbet"` 만 보면 두 피드가 섞인다. 구분은 `opbookmaker == "goldbet-live"` 와 새 `kind` 다
- 로그는 종목별 경기 수, 선택지 수, 마지막 성공 시각, 연속 실패 횟수

실패하면 마지막 성공 스냅샷을 유지하고, 빈 목록으로 방송을 덮어쓰지 않는다. 세션이 죽으면 Chrome을 다시 열고 허브부터 다시 기록한다. 연속 실패가 늘면 간격을 늘린다.

---

## 단계

### 1. 네트워크 로그

Chrome으로 라이브 허브를 연다. 축구, 농구, 테니스 탭과 경기 하나를 연다. 종목 목록 요청과 마켓 요청의 URL, 메서드, 응답 샘플을 `docs`에 적는다. 농구 `did`는 여기서 확정한다.

완료: 세 종목 모두, 진행 중 경기 id와 메인 배당이 들어 있는 응답 샘플이 있다.

### 2. 파서

샘플 JSON을 `BetburgerInfo`로 바꾸는 순수 함수. 브라우저 없이 샘플 파일로 검증한다.

완료: 샘플 경기의 1X2 또는 머니라인, 언오버가 화면과 같은 소수로 나온다. 잠긴 줄은 없다.

### 3. 세션 루프

Chrome이 그 요청을 다시 받게 하고, 파서를 돌린다. 변화만 모아 한 주기 스냅샷을 만든다.

완료: 한 경기의 배당이 바뀌면 다음 주기에 `odds`가 바뀌고, 경기가 끝나면 그 `eid`가 빠진다.

### 4. 피드

`GameServer`에 스위치를 넣고 `FeedServer`로 보낸다.

완료: 기존 goldbet 아비트리지 방송과 별도 목록으로 도착하고, `opbookmaker`가 `goldbet-live`다.

### 5. 화면 대조

라이브 경기가 있는 시간에 종목마다 한 경기씩, 사이트 화면과 피드의 팀, 스코어, 메인 배당을 대조한다.

완료: 세 종목 대조가 맞고, 가상 경기는 한 건도 없다.

---

## 하지 않는 것

- 엔드포인트를 추측해서 하드코딩
- 데이터센터 `HttpClient`만으로 1차를 끝내기
- `isLive`에 인플레이 여부를 넣기
- 아비트리지 goldbet 목록과 합치기
- 배팅, 로그인, 계정 쿠키를 피드에 실어 보내기
