using System;
using System.Collections;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using BetburgerServer.Constant;
using BetburgerServer.Model.Goldbet;
using Google.Protobuf.WellKnownTypes;
using Newtonsoft.Json.Linq;
using PinnacleWrapper.Data;
using SeastoryServer;
using static BetburgerServer.Constant.Utils;

namespace BetburgerServer.Controller
{
    public class GoldbetScraper
    {
        HttpClient m_client = null;
        Dictionary<int , SPORT> sportMap = new Dictionary<int, SPORT>()
        {
            { 1, SPORT.soccer },
            { 2, SPORT.basketball },
            { 5, SPORT.tennis }
        };
        private onWriteStatusEvent _onWriteStatus;

        List<string> live_sport_urls = new List<string>()
        {
            "https://www.goldbet.it/scommesse/live/calcio",
            "https://www.goldbet.it/scommesse/live/tennis",
            "https://www.goldbet.it/scommesse/live/basket"
        };

        private List<string> allow_sports = new List<string>()
        {
            "tennis",
            "calcio",
            "basket"
        };

        HashSet<string> existKeys = new HashSet<string>();

        //public List<GoldbetEvent> live_events = new List<GoldbetEvent>();

        public readonly ConcurrentDictionary<SPORT, ConcurrentDictionary<string, EventBets>> liveGames
            = new ConcurrentDictionary<SPORT, ConcurrentDictionary<string, EventBets>>();
        public GoldbetScraper(onWriteStatusEvent onWriteStatus)
        {
            _onWriteStatus = onWriteStatus;
            m_client = initHttpClient();
        }
        public HttpClient initHttpClient(bool bUseNewCookie = true)
        {
            HttpClientHandler handler = new HttpClientHandler()
            {
                AutomaticDecompression = DecompressionMethods.GZip | DecompressionMethods.Deflate
            };

            if (bUseNewCookie)
                Global.cookieContainer = new CookieContainer(300, 50, 20480);

#if USOCKS
            handler.Proxy = new WebProxy(string.Format("http://127.0.0.1:1080"));
            handler.UseProxy = true;
#elif OXYLABS
            handler.Proxy = new WebProxy(string.Format("pr.oxylabs.io:7777"));
            handler.Proxy.Credentials = new NetworkCredential(string.Format("customer-USER-sesstime-30-cc-{0}-sessid-{1}", Setting.Instance.ProxyRegion, Global.ProxySessionID), "");
            handler.UseProxy = true;
#endif
            handler.CookieContainer = Global.cookieContainer;

            HttpClient httpClientEx = new HttpClient(handler);
            httpClientEx.DefaultRequestHeaders.ExpectContinue = false;
            System.Net.ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12 | SecurityProtocolType.Tls11 | SecurityProtocolType.Tls;

            httpClientEx.DefaultRequestHeaders.Add("Host", "www.goldbet.it");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("sec-ch-ua", "\"Google Chrome\";v=\"143\", \"Chromium\";v=\"143\", \"Not A(Brand\";v=\"24\"");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("sec-ch-ua-platform", "\"Windows\"");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("sec-ch-ua-mobile", "?0");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("X-AcceptConsent", "true");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("X-IdCanale", "1");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("X-Verticale", "1");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("X-Brand", "8");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("Accept", "application/json, text/plain, */*");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("Sec-Fetch-Site", "same-origin");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("Sec-Fetch-Mode", "cors");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("Sec-Fetch-Dest", "empty");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("Referer", $"https://www.goldbet.it/scommesse/live/calcio");
            httpClientEx.DefaultRequestHeaders.TryAddWithoutValidation("Accept-Language", "en-US,en;q=0.9");

            return httpClientEx;
        }

        public async Task Scrap()
        {
            var tasks = new List<Task>
            {
                startScrap(),
                GetAllEvents(),
                GetAllEventsOdds()
            };

            await Task.WhenAll(tasks);
            await Task.Delay(5000);
        }
        public async Task startScrap()
        {
            CDPController.Instance.InitializeBrowser("https://www.goldbet.it/");
            while (GameConstants.bRun)
            {
                foreach (string url in live_sport_urls)
                {
                    CDPController.Instance.NavigateInvoke(url);
                    await Task.Delay(8000);

                    CDPController.Instance.ExecuteScript("document.querySelectorAll(\".row--teams_live_star.material-icons\").forEach(el => el.click());");
                    await Task.Delay(3000);
                }
                CDPController.Instance.ExecuteScript("Array.from(document.getElementsByClassName(\"item__description accapoText\")).find(el => el.innerText.trim().toLowerCase() === \"preferiti\")?.click();");
                await Task.Delay(300000);
            }

        }

        public async Task GetAllEvents()
        {
            while (GameConstants.bRun)
            {
                try
                {
                    CDPController.Instance.cdpRespBody = string.Empty;
                    bool isWaiting = await CDPController.Instance.WaitForEventRespBodyAsync();
                    if(!isWaiting)
                        continue;

                    string respBody = CDPController.Instance.cdpRespBody;
                    JObject jResp = JObject.Parse(respBody);

                    foreach (var jEvent in jResp["leo"])
                    {
                        string event_name = jEvent["enm"].ToString();
                        var jMarkets = jEvent["mktWbG"];
                        string sport_name = jEvent["snm"]?.ToString() ?? "";
                        if (!allow_sports.Contains(sport_name , StringComparer.OrdinalIgnoreCase))
                                continue;

                        string league = jEvent["tdsc"].ToString();
                        string eventId = jEvent["eid"].ToString();
                        string cid = jEvent["cid"].ToString();
                        string tid = jEvent["tid"].ToString();
                        string sid = jEvent["sid"].ToString();

                        SPORT sport = sportMap[Utils.ParseToInt(sid)];
                        var sportDict = liveGames.GetOrAdd(sportMap[Utils.ParseToInt(sid)], _ => new ConcurrentDictionary<string, EventBets>());
                        EventBets eventBets = new EventBets
                        {
                            EventName = event_name,
                            League = league,
                            leagueId = 0, // 필요시 leagueId 추가
                            home = event_name,
                            away = event_name,
                            eventId = eventId,
                            Bets = new List<BetInfo>()
                        };


                        foreach (var jMarket in jMarkets)
                        {
                            string sll = jMarket.First()["slI"].ToString();
                            string sslI = jMarket.First()["sslI"].ToString();
                            string marketName = jMarket.First()["mn"].ToString();

                            foreach (var jSel in jMarket.First()["ms"])
                            {
                                double handicap = Utils.ParseToDouble(jSel.First()["sl"]?.ToString());
                                foreach (var jAsl in jSel.First()["asl"])
                                {
                                    string si = jAsl["si"].ToString();
                                    string sn = jAsl["sn"].ToString();
                                    double ov = (double)jAsl["ov"];
                                    string mi = jAsl["mi"].ToString();
                                    string oi = jAsl["oi"].ToString();
                                    int ms = (int)jAsl["ms"];
                                    string sNL = jAsl["sNL"].ToString();
                                    int mti = (int)jAsl["mti"];

                                    PERIOD period = Utils.GetPeriod(marketName, sNL);

                                    MARKETTYPE market = Utils.TranslateMarket(marketName);
                                    if (market == MARKETTYPE.none)
                                        continue;

                                    SIDETYPE side = Utils.GetSide(sn, marketName);

                                    var bet = new BetInfo
                                    {
                                        Market = market,
                                        Period = period,
                                        Side = side,
                                        Odds = ov,
                                        Handicap = handicap
                                    };

                                    // 중복 방지
                                    if (!eventBets.Bets.Exists(b => b.Market == bet.Market &&
                                                                   b.Period == bet.Period &&
                                                                   b.Side == bet.Side &&
                                                                   b.Handicap == bet.Handicap))
                                    {
                                        eventBets.Bets.Add(bet);
                                    } 
                                }

                            }
                        }
                        sportDict[eventId] = eventBets;

                        UpdateGlobalGoldbetBets(sport, event_name, eventBets);

                    }
                }
                catch { }
                await Task.Delay(1200);
            }
        }
        private SemaphoreSlim _semaphore = new SemaphoreSlim(5);

        public async Task GetAllEventsOdds()
        {
            while (GameConstants.bRun)
            {
                try
                {
                    // SPORT 단위로 반복
                    foreach (var sportPair in liveGames)
                    {
                        SPORT sport = sportPair.Key;
                        var eventDict = sportPair.Value;

                        // 이벤트 단위 Task 생성
                        var tasks = eventDict.Values.Select(ev => GetLiveGameOdds(sport, ev)).ToList();

                        // 동시에 5개씩 처리
                        await Task.WhenAll(tasks);
                    }
                }
                catch { }

                await Task.Delay(500); // repeat every 0.5 seconds
            }
        }
        private async Task GetLiveGameOdds(SPORT sport, EventBets eventBets)
        {
            await _semaphore.WaitAsync();
            try
            {
                string fetchScript = $"fetch('https://www.goldbet.it/api/sport/live/getDetailsEventLive/{sportMap.GetKeyByValue(sport)}/{eventBets.eventId}',{{headers:{{'accept':'application/json, text/plain, */*','accept-language':'en-US,en;q=0.9','content-type':'application/json','x-acceptconsent':'true','x-brand':'1','x-idcanale':'1','x-verticale':'8'}},method:'GET',credentials:'include'}}).then(res=>res.text())";
                string eventResp = CDPController.Instance.ExecuteScript(fetchScript, true, true);

                JObject jResp = JObject.Parse(eventResp);

                foreach (var jMarket in jResp["mktWbD"])
                {
                    string marketName = jMarket.First()["mn"].ToString();
                    PERIOD period = Utils.GetPeriod(marketName, jMarket.First()["ms"].First().First()["sNL"].ToString());
                    MARKETTYPE market = Utils.TranslateMarket(marketName);
                    if (market == MARKETTYPE.none) continue;

                    foreach (var jSel in jMarket.First()["ms"])
                    {
                        double handicap = Utils.ParseToDouble(jSel.First()["sl"]?.ToString());

                        foreach (var jAsl in jSel.First()["asl"])
                        {
                            SIDETYPE side = Utils.GetSide(jAsl["sn"].ToString(), marketName);
                            double odds = (double)jAsl["ov"];

                            var bet = new BetInfo
                            {
                                Market = market,
                                Period = period,
                                Side = side,
                                Odds = odds,
                                Handicap = handicap
                            };

                            // deduplicate and update
                            lock (eventBets.Bets)
                            {
                                var exist = eventBets.Bets.FirstOrDefault(b =>
                                    b.Market == bet.Market &&
                                    b.Period == bet.Period &&
                                    b.Side == bet.Side &&
                                    b.Handicap == bet.Handicap
                                );

                                if (exist != null)
                                    exist.Odds = bet.Odds; // update to the latest odds
                                else
                                    eventBets.Bets.Add(bet);
                            }
                        }
                    }
                }
                lock (Global._lock)
                {
                    UpdateGlobalGoldbetBets(sport, eventBets.EventName, eventBets);
                }
            }
            catch { }
            finally
            {
                _semaphore.Release();
            }
        }
        private void UpdateGlobalGoldbetBets(SPORT sport, string eventKey, EventBets eventBets)
        {
            lock (Global._lock)
            {
                var dict = Utils.goldbetBets.GetOrAdd(sport, _ => new ConcurrentDictionary<string, EventBets>());
                dict[eventKey] = eventBets;
            }
        }


    }
}
