// live-scanner: fast parallel "is this YouTube channel live right now?" sweeper.
//
// usage: live-scanner <targets.json> <out.json> [concurrency]
//   targets.json : [{"id": "...", "url": "https://www.youtube.com/@name"}, ...]
//   out.json     : [{"id","url","state","video_id","channel_id","embeddable","title","note"}, ...]
//
// state is one of: live | live_noembed | offline | not_found | not_youtube | error
// ("error" = network problem / bot-check; it is NEVER treated as "offline" by the engine.)

use futures::stream::{self, StreamExt};
use regex::Regex;
use reqwest::header::{HeaderMap, HeaderValue, ACCEPT_LANGUAGE, COOKIE};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{env, fs, process, time::Duration};

const UA: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 \
                  (KHTML, like Gecko) Chrome/124.0 Safari/537.36";

#[derive(Deserialize)]
struct Target {
    id: String,
    url: String,
}

#[derive(Serialize, Default)]
struct Out {
    id: String,
    url: String,
    state: String,
    video_id: String,
    channel_id: String,
    embeddable: Option<bool>,
    title: String,
    note: String,
}

struct Res {
    vid: Regex,
    chan: Regex,
    player: Regex,
    chan_id: Regex,
}

enum Kind {
    Video(String),
    Channel(String),
    Other,
}

fn parse_kind(raw: &str, r: &Res) -> Kind {
    let mut u = raw.trim().to_string();
    if !(u.starts_with("http://") || u.starts_with("https://")) {
        u = format!("https://{}", u.trim_start_matches('/'));
    }
    let low = u.to_lowercase();
    if !(low.contains("youtube.com") || low.contains("youtu.be") || low.contains("youtube-nocookie.com")) {
        return Kind::Other;
    }
    if let Some(c) = r.vid.captures(&u) {
        return Kind::Video(c[1].to_string());
    }
    if let Some(c) = r.chan.captures(&u) {
        return Kind::Channel(c[1].to_string());
    }
    Kind::Other
}

/// GET with retries. Returns (status, body); (0, "") means blocked / network failure.
async fn get(client: &reqwest::Client, url: &str) -> (u16, String) {
    for i in 0..3u64 {
        match client.get(url).send().await {
            Ok(resp) => {
                let code = resp.status().as_u16();
                let final_url = resp.url().to_string();
                let body = resp.text().await.unwrap_or_default();
                let head: String = body.chars().take(5000).collect::<String>().to_lowercase();
                let blocked = matches!(code, 429 | 500 | 502 | 503)
                    || final_url.contains("consent.youtube.com")
                    || head.contains("unusual traffic");
                if !blocked {
                    return (code, body);
                }
            }
            Err(_) => {}
        }
        if i < 2 {
            tokio::time::sleep(Duration::from_millis(800 * (i + 1))).await;
        }
    }
    (0, String::new())
}

fn player_response(html: &str, re: &Regex) -> Option<Value> {
    for m in re.find_iter(html) {
        let rest = &html[m.end()..];
        let mut it = serde_json::Deserializer::from_str(rest).into_iter::<Value>();
        if let Some(Ok(v)) = it.next() {
            if v.is_object() {
                return Some(v);
            }
        }
    }
    None
}

async fn scan_one(client: &reqwest::Client, t: Target, r: &Res) -> Out {
    let mut o = Out {
        id: t.id.clone(),
        url: t.url.clone(),
        state: "error".into(),
        ..Default::default()
    };
    let (page_url, is_chan) = match parse_kind(&t.url, r) {
        Kind::Video(v) => {
            o.video_id = v.clone();
            (format!("https://www.youtube.com/watch?v={}", v), false)
        }
        Kind::Channel(p) => (format!("https://www.youtube.com{}/live", p), true),
        Kind::Other => {
            o.state = "not_youtube".into();
            return o;
        }
    };
    let (code, html) = get(client, &page_url).await;
    if code == 404 {
        o.state = "not_found".into();
        return o;
    }
    if code != 200 || html.is_empty() {
        o.note = format!("http {}", code);
        return o;
    }
    if is_chan {
        if let Some(c) = r.chan_id.captures(&html) {
            o.channel_id = c[1].to_string();
        }
    }
    let pr = match player_response(&html, &r.player) {
        Some(p) => p,
        None => {
            // channel page with no player = no current live stream
            o.state = if is_chan { "offline".into() } else { "error".into() };
            if !is_chan {
                o.note = "no player data".into();
            }
            return o;
        }
    };
    let vd = &pr["videoDetails"];
    let live = vd["isLive"].as_bool().unwrap_or(false)
        || pr["microformat"]["playerMicroformatRenderer"]["liveBroadcastDetails"]["isLiveNow"]
            .as_bool()
            .unwrap_or(false);
    if let Some(v) = vd["videoId"].as_str() {
        o.video_id = v.to_string();
    }
    if let Some(c) = vd["channelId"].as_str() {
        o.channel_id = c.to_string();
    }
    o.title = vd["title"].as_str().unwrap_or("").to_string();
    o.embeddable = pr["playabilityStatus"]["playableInEmbed"].as_bool();
    o.state = if !live {
        "offline".into()
    } else if o.embeddable == Some(false) {
        "live_noembed".into()
    } else {
        "live".into()
    };
    o
}

#[tokio::main]
async fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() < 3 {
        eprintln!("usage: live-scanner <targets.json> <out.json> [concurrency]");
        process::exit(2);
    }
    let conc: usize = args.get(3).and_then(|s| s.parse().ok()).unwrap_or(48);
    let text = fs::read_to_string(&args[1]).unwrap_or_else(|e| {
        eprintln!("cannot read targets: {}", e);
        process::exit(2)
    });
    let targets: Vec<Target> = serde_json::from_str(&text).unwrap_or_else(|e| {
        eprintln!("bad targets json: {}", e);
        process::exit(2)
    });

    let res: &'static Res = Box::leak(Box::new(Res {
        vid: Regex::new(r"(?:youtu\.be/|[?&]v=|/(?:live|embed|shorts|v)/)([\w-]{11})").unwrap(),
        chan: Regex::new(r"youtube\.com(/(?:channel/UC[\w-]{22}|@[^/?#]+|c/[^/?#]+|user/[^/?#]+))").unwrap(),
        player: Regex::new(r"ytInitialPlayerResponse\s*=\s*").unwrap(),
        chan_id: Regex::new(r#""(?:channelId|externalId)":"(UC[\w-]{22})""#).unwrap(),
    }));

    let mut headers = HeaderMap::new();
    headers.insert(ACCEPT_LANGUAGE, HeaderValue::from_static("en-US,en;q=0.9"));
    headers.insert(COOKIE, HeaderValue::from_static("CONSENT=YES+1; SOCS=CAI"));
    let client = reqwest::Client::builder()
        .user_agent(UA)
        .default_headers(headers)
        .timeout(Duration::from_secs(15))
        .build()
        .expect("http client");

    let total = targets.len();
    let outs: Vec<Out> = stream::iter(targets)
        .map(|t| {
            let c = client.clone();
            async move { scan_one(&c, t, res).await }
        })
        .buffer_unordered(conc)
        .collect()
        .await;

    let live = outs.iter().filter(|o| o.state == "live").count();
    let err = outs.iter().filter(|o| o.state == "error").count();
    eprintln!("scanned {} | live {} | errors {}", total, live, err);
    fs::write(&args[2], serde_json::to_string(&outs).unwrap()).expect("write output");
}
