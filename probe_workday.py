"""TEMPORARY (feat/workday only, removed before merge): how Workday's Cloudflare treats GitHub's runners."""
import time
import poller

cfg = poller.load_config("targets.json")
boards = [c for c in cfg.companies if c["ats"] == "workday"]


def discovery(company):
    host, tenant, site = poller.workday_parts(company["slug"])
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    try:
        data = poller.http_json(url, poller.workday_query({}, limit=1), poller.workday_headers(host, site))
        return f"200 total={data.get('total')}"
    except poller.FetchError as e:
        return f"ERR {e}"


for label, gap, items in (("A: 4 s apart", 4.0, boards), ("B: 8 s apart", 8.0, boards[:12])):
    print(f"== {label}")
    start, refused = time.monotonic(), []
    for index, company in enumerate(items):
        result = discovery(company)
        print(f"  {time.monotonic() - start:6.1f}s  #{index + 1:2} {company['name']:24} {result}", flush=True)
        if "429" in result:
            refused.append(company)
        time.sleep(gap)
    print(f"  {len(refused)} of {len(items)} refused")
    if refused:
        print("  waiting 90 s, then retrying the refused ones once", flush=True)
        time.sleep(90)
        for company in refused[:6]:
            print(f"  retry {company['name']:24} {discovery(company)}", flush=True)
            time.sleep(gap)
    time.sleep(60)
