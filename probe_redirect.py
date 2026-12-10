import httpx
for u in ["https://thelinelogic.com/","https://thelinelogic.com/api/plays","https://www.thelinelogic.com/","http://thelinelogic.com/","https://thelinelogic.com/healthz"]:
    try:
        r=httpx.get(u,timeout=30,follow_redirects=False)
        print(u,r.status_code,r.headers.get('location'),r.headers.get('server'),len(r.content))
    except Exception as e: print(u,'ERR',e)
