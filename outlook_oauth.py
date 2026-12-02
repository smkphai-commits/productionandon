
"""Personal Outlook.com OAuth2 using Microsoft MSAL device-code flow."""
import json, os, time
try:
    import msal
except ImportError:
    msal = None
import requests
import base64
import mimetypes

AUTHORITY = "https://login.microsoftonline.com/consumers"
SCOPES = ["Mail.Send"]
TOKEN_PATH = os.environ.get("OUTLOOK_TOKEN_PATH", ".outlook_msal_cache.json")
GRAPH_SEND = "https://graph.microsoft.com/v1.0/me/sendMail"

def _cache():
    c=msal.SerializableTokenCache()
    if os.path.exists(TOKEN_PATH):
        try: c.deserialize(open(TOKEN_PATH,encoding="utf-8").read())
        except Exception: pass
    return c

def _save(c):
    if c.has_state_changed:
        with open(TOKEN_PATH,"w",encoding="utf-8") as f: f.write(c.serialize())
        try: os.chmod(TOKEN_PATH,0o600)
        except OSError: pass

def _require_msal():
    if msal is None:
        raise RuntimeError(
            "Microsoft Outlook support needs the 'msal' package. "
            "Install it in the production system virtual environment with: "
            "python -m pip install msal>=1.30.0"
        )

def app(client_id):
    _require_msal()
    return msal.PublicClientApplication(client_id, authority=AUTHORITY, token_cache=_cache())

def begin_device_login(client_id):
    _require_msal()
    c=_cache()
    a=msal.PublicClientApplication(client_id, authority=AUTHORITY, token_cache=c)
    flow=a.initiate_device_flow(scopes=SCOPES)
    if "user_code" not in flow:
        raise RuntimeError(flow.get("error_description") or json.dumps(flow))
    # Return only data needed by the UI; polling happens through finish_device_login.
    return {"user_code":flow["user_code"], "verification_uri":flow.get("verification_uri") or flow.get("verification_uri_complete"),
            "message":flow.get("message","Open the Microsoft verification URL and enter the code."),
            "expires_at":time.time()+int(flow.get("expires_in",900)), "flow":flow}

def finish_device_login(client_id, flow):
    _require_msal()
    c=_cache()
    a=msal.PublicClientApplication(client_id, authority=AUTHORITY, token_cache=c)
    result=a.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        raise RuntimeError(result.get("error_description") or result.get("error") or "Outlook authorization failed.")
    _save(c)
    return result.get("id_token_claims",{}).get("preferred_username") or result.get("id_token_claims",{}).get("email")

def get_token(client_id):
    _require_msal()
    c=_cache()
    a=msal.PublicClientApplication(client_id, authority=AUTHORITY, token_cache=c)
    accounts=a.get_accounts()
    result=a.acquire_token_silent(SCOPES, account=accounts[0]) if accounts else None
    if not result:
        raise RuntimeError("Outlook is not connected. Click Connect Outlook.")
    _save(c)
    return result["access_token"], (accounts[0].get("username") if accounts else None)

def send_mail(client_id, to_list, cc_list, subject, html_body, attachment_bytes=None, attachment_filename=None):
    token, account = get_token(client_id)
    def recips(items): return [{"emailAddress":{"address":x.strip()}} for x in items if x.strip()]
    message={"subject":subject,"body":{"contentType":"HTML","content":html_body},
             "toRecipients":recips(to_list),"ccRecipients":recips(cc_list)}
    if attachment_bytes:
        filename = attachment_filename or "SMK_attachment.bin"
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if filename.lower().endswith(".xlsx"):
            content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        message["attachments"]=[{
            "@odata.type":"#microsoft.graph.fileAttachment",
            "name":filename,
            "contentType":content_type,
            "contentBytes":base64.b64encode(attachment_bytes).decode("ascii"),
        }]
    payload={"message":message, "saveToSentItems":True}
    r=requests.post(GRAPH_SEND,headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"},
                    json=payload,timeout=30)
    if r.status_code != 202:
        raise RuntimeError(f"Microsoft Graph sendMail failed: HTTP {r.status_code}: {r.text[:1000]}")
    request_id = r.headers.get("request-id") or r.headers.get("client-request-id") or "not returned"
    return f"Microsoft Graph accepted sendMail (HTTP 202); account={account or 'connected account'}; request-id={request_id}. This confirms provider acceptance, not final inbox delivery."

def status(client_id):
    if msal is None:
        return None
    c=_cache()
    a=msal.PublicClientApplication(client_id,authority=AUTHORITY,token_cache=c)
    accts=a.get_accounts()
    return accts[0].get("username") if accts else None

def disconnect():
    try: os.remove(TOKEN_PATH)
    except FileNotFoundError: pass
