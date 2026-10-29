# Plan: BetBurger Surebet 필터

2026-10-22에 로그인된 Surebet 화면에서 읽었다. 필터는 저장하지 않았고 베팅하지 않았다. 매뉴얼과 화면이 다르면 화면을 기준으로 한다.

라이브 구독은 2026-10-26까지 열려 있다. 프리매치 구독은 2020-11-19에 끝났고, 편집 화면에 예전 필터만 남아 있다.

확인한 곳:

- 스캐너 `https://www.betburger.com/arbs/live` 왼쪽 필터 목록, 정렬, 표시 옵션
- Account → Filters 의 Surebets Live, Surebets Prematch 편집 화면
- 공식 설명 [Filters Adjustment](https://www.betburger.com/manual/filter-adjustment), [Live Period Filtering](https://www.betburger.com/manual/live-period-filtering), [Outcome filtering](https://www.betburger.com/manual/filtering-the-outcomes)

---

## 목록에 남는 규칙

체크된 필터는 합집합이다. 한 필터 안에서는 아래 조건이 모두 맞아야 남는다. 지금 스캐너에는 `superbet`, `Betplay`, `betano`가 켜져 있고 `Matches On Break`, `demo`는 꺼져 있다.

켜진 필터를 통과한 예: 테니스 Banerjee 대 Sahita, 수익 3.70%, Pinnacle 핸디 −5.5(1.73)와 Superbet 핸디 +5.5(2.60). `superbet` 필터가 Superbet을 필수로 두고 Pinnacle을 상대 북으로 허용하며, 수익 1–20%, 배당 1.6–5, 테니스를 포함한다.

정렬, 페이지 크기, 배당 표기, 이벤트 묶기, Hidden 목록은 어떤 슈어벳이 계산에 들어가는지를 바꾸지 않는다.

| 목록 옵션 | 화면 값 | 하는 일 |
|---|---|---|
| Sorting | Percentage, Age (newest), Age (oldest), Event start, Middle | 순서만 바꾼다. 지금은 Percentage |
| Settings | Auto update 켬, Sound alerts 끔, Push alerts 끔, Group by event 켬 | 갱신과 알림, 같은 경기 묶기 |
| Surebets to show | 10, 20 | 한 페이지 개수. 지금은 10 |
| Odds type | Decimal, Hong Kong, American, Fractional, Indonesian | 표시 형식. 지금은 Decimal |
| Hidden | 아브 0, 이벤트 0, 아웃컴 0, 북 이벤트 0 | 사용자가 숨긴 항목 |

---

## 라이브 필터

편집 화면 라벨은 아래와 같다. 저장 필드 이름이 라벨과 다른 것만 괄호에 적는다.

### 수익과 미들

| 화면 | 남기는 것 | 빼는 것 |
|---|---|---|
| Surebet % 최소·최대 | 그 구간. 도움말은 이 값을 그 슈어벳의 수익률(ROI)이라고 부른다 | 최소 미만, 최대 초과 |
| Show Surebets | 일반 슈어벳 | 끄면 일반 슈어벳 |
| Show Middles | 미들 | 끄면 미들 |
| Middle size 최소·최대 | 그 간격. 오버 3.5와 언더 4.5는 크기 1 | 구간 밖. 비어 있으면 크기로 거르지 않는다 |

이 계정의 라이브 필터는 Show Surebets와 Show Middles가 모두 켜져 있고 Middle size는 비어 있다.

### 시간

| 화면 | 단위 | 남기는 것 | 빼는 것 |
|---|---|---|---|
| Age 최소·최대 | 초 | 최소 이상, 최대 이하 | 더 젊은 것, 더 오래된 것. 한쪽이 비면 그 방향은 제한이 없다 |
| Periods | All, Current, Next, Without Current | 아래 기간 규칙 | 선택에 없는 기간 |
| Matches On Break (`paused`) |  | 세트·하프·쿼터 사이 휴식 중인 경기. 휴식 중에는 배당이 느리게 움직인다 | 진행 중인 플레이 |
| Match minute 최소·최대 | 분 | 축구의 그 분 구간 | 구간 밖. 축구에만 적용. 비어 있으면 제한이 없다 |

Periods는 이 계정에서 모두 All이다.

- Current: 지금 진행 중인 기간만. 테니스 1세트 8게임이면 그 게임과 그 세트만 남는다.
- Next: 그 게임, 그 세트, 경기 전체를 빼고 그 다음 기간을 남긴다.
- Without Current: 지금 진행 중인 게임과 세트를 뺀다.
- 매뉴얼은 축구와 하키는 Without Current에서도 진행 중 슈어벳이 남는다고 적는다. 화면의 선택지는 네 개이고, 예전 매뉴얼의 Only quarters는 없다. 쿼터는 농구 기간 트리의 Quarter다.

### 배당과 라인

| 화면 | 필드 | 빼는 것 |
|---|---|---|
| Odds 최소·최대 | `min_koef`, `max_koef` | 구간 밖 배당이 하나라도 있는 슈어벳. 비어 있으면 제한이 없다 |
| Hide Integer Values | `hide_decimal_values` | 푸시가 가능한 정수 핸디·합계. 예는 합계 3, 핸디 2. 예전 매뉴얼의 Hide Decimals와 문구가 다르고 화면은 정수 라인이다 |
| Hide Quarter Values | `hide_quarter_values` | 스테이크가 둘로 나뉘어 절반 승이 되는 0.25 단위 라인 |
| Hide Lay Bets | `hide_lay_bets` | 익스체인지의 Lay |
| Same Rules | `only_rules_group` | 같은 결과라도 정산 규칙이 다른 북의 조합. 예는 경고 두 장을 레드카드로 보는지 |
| Different Bookmakers | `only_diff_book` | 같은 북의 서로 다른 결과로 만든 슈어벳 |

이 계정의 라이브 필터는 Same Rules와 Different Bookmakers가 켜져 있고, 정수·쿼터·Lay 숨기기는 꺼져 있다.

### 북메이커

라이브 목록은 164개다. 체크된 북만 다리에 올 수 있다. 체크한 뒤 필수 상태인 북은 그 슈어벳의 다리 중 하나여야 한다. 저장 때 그 행은 `bookmakers2`로 넘어간다. 화면에는 All Bookmakers와 Required Bookmakers 두 머리가 있다.

Pinnacle은 있다. Goldbet이라는 이름은 없고 Goldbetshop이 있다.

### 종목과 기간

종목을 펼치면 기간을 개별적으로 끌 수 있다. 기간을 끄면 그 기간의 슈어벳만 빠진다. 이 계정에서 켜진 세 필터는 축구, 농구, 테니스만 남겨 두었고 그 기간은 모두 켜져 있다.

축구:

- Match (with Overtime and Penalties)
- Regular Time
- Overtime
- Penalties
- Half
- To Qualify
- To Win Outright

농구:

- Match (with Overtime)
- Regular Time
- Overtime
- Half
- Quarter
- 2nd Half with Overtime
- To Qualify
- To Win Outright

테니스:

- Match
- Match (Superset)
- Set
- Game
- To Win Outright

그 밖에 라이브 종목은 일반 경기 39개와 E-Sports 폴더다. `demo`와 Matches On Break는 67개 종목이 모두 켜져 있다.

### 마켓

그룹을 끄면 그 그룹 전체가 빠진다. 펼치면 개별 마켓만 끌 수 있다. 이 계정 필터는 그룹이 모두 켜져 있다. 라이브에서 센 개수:

| 그룹 | 개수 | 안에 있는 것 |
|---|---|---|
| 1X2 & ML | 4 | 1X2, Double Chance, Moneyline, Kills |
| Handicaps | 9 | Asian Handicap, European Handicap, Draw no bet, 세트·맵·킬 핸디 |
| Totals | 17 | Total, 3Way Total, 세트·맵·킬 합계 |
| Ind. totals | 6 | 팀별 합계, 3Way 팀 합계 |
| Statistics | 156 | 파울, 슈팅, 오프사이드, 킬 같은 경기 기록 |
| Additionals | 176 | Away No Bet, Home No Bet, Odd/Even, Correct Score, Team to win to Nil, Both teams score N points |
| Corners | 23 | 코너의 1X2, 핸디, 합계, 정확한 개수 |
| Bookings | 62 | 카드의 1X2, 핸디, 합계, 정확한 개수 |
| Players | 176 | 선수 득점, 어시스트, 카드 같은 개인 기록 |

예전 매뉴얼의 Game winner 그룹은 없다. 테니스 한 게임은 기간 트리의 Game이다.

### 나라와 리그

나라 233개는 이 계정에서 모두 켜져 있다. 끄면 그 나라 경기가 빠진다.

Included Leagues에 넣은 리그만 남고, Excluded Leagues에 넣은 리그는 빠진다. 각각 40개까지다. 이 계정의 필터는 둘 다 비어 있다.

---

## 프리매치 필터

`stoiximan` 필터에는 Periods, Matches On Break, Match minute가 없다. 라이브와 다른 항목:

| 화면 | 필드 | 이 필터의 값 | 하는 일 |
|---|---|---|---|
| Age | `min_age`, `max_age` | 비어 있음 | 단위는 분 |
| APR | `min_roi`, `max_roi` | 비어 있음 | 최소·최대가 따로 있다. 비어 있으면 제한이 없다 |
| Outcomes | `outcomes[]` 2, 3 | 둘 다 켬 | 2는 홈·원정이나 오버·언더, 3은 승무패. 끈 결과 수는 빠진다 |
| Events Start After | 일·시·분 최소 | 0일 0시간 0분 | 이보다 일찍 시작하는 경기는 빠진다 |
| Events Start Within | 일·시·분 최대 | 7일 0시간 0분 | 이보다 늦게 시작하는 경기는 빠진다 |
| Same Rules | `only_rules_group` | 끔 | 정산 규칙이 달라도 남긴다 |
| Different Bookmakers | `only_diff_book` | 끔 | 같은 북 안의 슈어벳도 남긴다 |

Surebet %는 0–20이다. 입력창에 최소 속성으로 −1이 박혀 있지는 않다. 매뉴얼은 프리매치 하한을 −1%, 라이브 하한을 0%라고 적는다.

허용 북은 Betfair와 Stoiximan이고 Stoiximan이 필수이다. 프리매치 북 목록에는 라이브에 없는 Bodog, Boylesports, Kladise, StanleybetInfo가 더 있다.

---

## 이 계정에 저장된 라이브 필터

| 이름 | 스캐너 | 수익 | 나이 | 배당 | 북 | 종목 | 그 밖 |
|---|---|---|---|---|---|---|---|
| superbet | 켬 | 1–20% | 최소 10초 | 1.6–5.0 | Betfair, Pinnacle 허용. Superbet 필수 | 축구, 농구, 테니스 | 기간·마켓 그룹은 모두 켬 |
| Betplay | 켬 | 1–20% | 최소 10초 | 1.6–5.0 | Pinnacle 허용. Betplay 필수 | 축구, 농구, 테니스 | 같음 |
| betano | 켬 | 0–20% | 최소 10초 | 1.6–5.0 | Pinnacle 허용. Stoiximan 필수 | 축구, 농구, 테니스 | 이름과 달리 Betano 북은 선택되어 있지 않다 |
| demo | 끔 | 0–20% | 최소 10초 | 제한 없음 | 164개 중 138개 허용. 필수 표시는 체크된 북과 빠진 북 모두에 붙어 있다 | 67개 전부 | 나라 233개 전부, 마켓 그룹 전부 |
| Matches On Break | 끔 | 0–20% | 제한 없음 | 제한 없음 | 138개 허용. 필수 표시 163개 | 67개 전부 | Matches On Break만 켜짐 |

다섯 필터 모두 Middle size, Match minute, 리그 포함·제외는 비어 있다. Same Rules와 Different Bookmakers는 켜져 있고, 정수·쿼터·Lay 숨기기는 꺼져 있다. Periods는 All이다.
