import streamlit as st
import requests
from bs4 import BeautifulSoup
from urllib.parse import urlparse, urljoin
import google.generativeai as genai
import re
import pandas as pd
import urllib3
import ssl
import datetime
import os
import time
import html as html_lib
from concurrent.futures import ThreadPoolExecutor, as_completed
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# --- 1. 基本設定 ---
st.set_page_config(page_title="Web検品ディレクター Pro", layout="wide")
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- 2. ログイン機能 ---
def check_password():
    if "password_correct" not in st.session_state:
        st.session_state.password_correct = False
    if st.session_state.password_correct:
        return True
    st.title("🔑 ログイン：Web検品ディレクター Pro")
    pwd = st.text_input("パスワードを入力してください", type="password")
    if st.button("ログイン"):
        if pwd == st.secrets.get("TOOL_PASSWORD"):
            st.session_state.password_correct = True
            st.rerun()
        else:
            st.error("パスワードが正しくありません")
    return False

if not check_password():
    st.stop()

INTERNAL_API_KEY = st.secrets.get("GEMINI_API_KEY", "")

# --- 3. ネットワーク設定 ---
def get_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8"
    })
    retries = Retry(
        total=1,
        backoff_factor=0.5,
        status_forcelist=[500, 502, 503, 504],
        raise_on_status=False
    )
    class SimpleSSLAdapter(HTTPAdapter):
        def init_poolmanager(self, *args, **kwargs):
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            kwargs['ssl_context'] = ctx
            return super().init_poolmanager(*args, **kwargs)
            
    adapter = SimpleSSLAdapter(max_retries=retries)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session

# --- 4. AIモデルリスト取得（Flash優先＆フォールバック用） ---
@st.cache_resource
def get_candidate_models(api_key):
    try:
        genai.configure(api_key=api_key)
        available = [m.name for m in genai.list_models() if 'generateContent' in m.supported_generation_methods]
        
        # クォータ上限が緩いFlash系を最優先に並べ替え
        preferred_order = [
            "models/gemini-2.5-flash",
            "models/gemini-2.0-flash",
            "models/gemini-2.0-flash-lite",
            "models/gemini-1.5-flash",
            "models/gemini-1.5-flash-latest",
            "models/gemini-2.5-pro",
            "models/gemini-1.5-pro"
        ]
        sorted_models = [m for m in preferred_order if m in available]
        # リストにない利用可能モデル（flash系優先）も後ろに追加
        for m in available:
            if m not in sorted_models and ("flash" in m.lower() or "pro" in m.lower()):
                sorted_models.append(m)
        return sorted_models if sorted_models else available
    except Exception:
        return []

# --- AIリトライ＆モデル自動切替関数 ---
def generate_ai_content_with_fallback(candidate_models, full_prompt):
    last_err = ""
    for model_name in candidate_models[:3]:  # 最大3つのモデルを順に試す
        model = genai.GenerativeModel(model_name)
        for attempt in range(2):
            try:
                res = model.generate_content(full_prompt, request_options={"timeout": 45})
                if not res.candidates or not res.text:
                    if res.prompt_feedback and res.prompt_feedback.block_reason:
                        return "", f"AIブロック ({res.prompt_feedback.block_reason})"
                    return "", "空の応答"
                return res.text.strip(), None
            except Exception as e:
                err_str = str(e)
                last_err = err_str
                if "429" in err_str or "quota" in err_str.lower():
                    # クォータ超過なら少し待って、ダメなら次のモデルへ即切替
                    time.sleep(2)
                    break
                else:
                    time.sleep(1)
    return "", last_err

# --- 5. 個別ページ検品エンジン ---
def inspect_single_page(url, candidate_models, session, auth_info, reported_dead_assets, global_checked_assets):
    try:
        res = session.get(url, auth=auth_info, timeout=(5, 15), verify=False)
        res.encoding = res.apparent_encoding
        if res.status_code != 200:
            return {"url": url, "issue": f"⚠️ 読込失敗 (ステータス: {res.status_code})"}

        raw_html = res.text
        soup = BeautifulSoup(raw_html, 'html.parser')
        effective_base = urljoin(res.url, soup.find('base', href=True)['href']) if soup.find('base', href=True) else res.url
        
        # 資産抽出
        assets = set()
        for tag, attr in [('img','src'),('link','href'),('script','src')]:
            for item in soup.find_all(tag, **{attr: True}):
                assets.add(urljoin(effective_base, item[attr]))
        for meta in soup.find_all('meta', content=True):
            content = meta['content']
            if content.startswith(('http', '/', '.')) or any(ext in content.lower() for ext in ['.jpg','.png','.webp','.svg','.ico']):
                assets.add(urljoin(effective_base, content))

        # リンク切れチェック
        dead_list = []
        for a_url in assets:
            if a_url not in global_checked_assets:
                try:
                    a_res = session.head(a_url, auth=auth_info, timeout=3, verify=False, allow_redirects=True)
                    if a_res.status_code in [404, 405]:
                        a_res = session.get(a_url, auth=auth_info, timeout=3, verify=False, stream=True)
                    global_checked_assets[a_url] = a_res.status_code
                except:
                    global_checked_assets[a_url] = 999

            if global_checked_assets[a_url] >= 400:
                if a_url not in reported_dead_assets:
                    dead_list.append(f"❌ リンク切れ({global_checked_assets[a_url]}): {a_url}")
                    reported_dead_assets.add(a_url)

        # 行番号付与
        numbered_lines = [f"{i+1}: {line}" for i, line in enumerate(raw_html.splitlines())]
        numbered_html = "\n".join(numbered_lines[:2000])

        prompt = f"""あなたは冷徹なWebデバッグ・プログラムです。URL: {url} のソースを行番号付きで解析し、不備を報告せよ。

        【デバッグ項目と報告形式】
        指摘は必ず以下の形式を守り、問題の箇所をソースから直接「引用」して説明せよ：
        [L:行番号] カテゴリ名: 「引用テキスト」は〜という不備です。

        1. 物理的な文字バグ:
           ・誤字（例：お引きたえ、綿密→念密 等）。
           ・文章内の不自然な空白（例：「発 生」）。
           ・助詞の重複や脱字（例：「〜をを」、「自分せい」）。
           ・環境依存文字。
        2. 表記の不統一: 「お問い合わせ」と「お問合せ」の混在等。
        3. 物理的不整合:
           ・電話番号不一致。
           ・HTMLの `datetime` 属性と、画面表示日付の「年月日」の食い違い（未来の日付自体は許容）。
        4. コピペの痕跡: alt属性や本文の他社名残り。

        【スペース判定ルール】
        ・「 | 」や「 - 」で区切られたタイトル・パンくず内のスペースはデザイン意図としてスルー。
        ・住所（番地とビル名の間）のスペースは正常としてスルー。

        【禁止事項】
        ・アドバイス、正常報告（問題ありません等）、空の見出し出力は禁止。
        ・不備がなければ『なし』。"""
        
        full_prompt = prompt + "\n\n行番号付きHTMLソース:\n" + numbered_html[:25000]
        
        ai_raw_text, ai_err = generate_ai_content_with_fallback(candidate_models, full_prompt)
        
        if ai_err:
            short_err = ai_err[:120].replace('\n', ' ')
            ai_issue = f"⚠️ AI解析エラー: {short_err}"
        else:
            ai_issue = html_lib.escape(ai_raw_text)
            if any(ok in ai_issue for ok in ["なし", "問題ありません"]): 
                ai_issue = ""

        final = []
        if dead_list:
            final.append("**物理エラー**\n" + "\n".join(dead_list))
        if ai_issue:
            final.append("**検品指摘**\n" + ai_issue)
        return {"url": url, "issue": "\n\n".join(final) if final else "✅ 問題なし"}

    except requests.exceptions.Timeout:
        return {"url": url, "issue": "⚠️ サーバー接続タイムアウト（応答なし）"}
    except requests.exceptions.RequestException as e:
        return {"url": url, "issue": f"⚠️ 通信エラー: {str(e)}"}
    except Exception as e:
        return {"url": url, "issue": f"⚠️ 解析エラー: {str(e)}"}

# --- 6. UI ---
st.title("🔍 Web検品ディレクター Pro")

candidate_models = get_candidate_models(INTERNAL_API_KEY) if INTERNAL_API_KEY else []
active_model_label = candidate_models[0].replace("models/", "") if candidate_models else "未検出"
st.caption(f"Ver. 59.0 | クォータ回避・モデル自動切替版（優先モデル: {active_model_label}）")

st.sidebar.title("🛠 設定")
b_user = st.sidebar.text_input("Basic認証 ユーザー名")
b_pass = st.sidebar.text_input("Basic認証 パスワード", type="password")
uploaded_file = st.file_uploader("URLリスト (.xml または .txt)", type=["xml", "txt"])

if uploaded_file and INTERNAL_API_KEY:
    sitemap_stem = os.path.splitext(uploaded_file.name)[0]
    date_str = datetime.date.today().strftime('%Y-%m-%d')
    report_name = f"{sitemap_stem}_report_{date_str}.html"
    
    if not candidate_models:
        st.error("利用可能なAIモデルが見つかりませんでした。APIキーの設定を確認してください。")
        st.stop()

    content = uploaded_file.read().decode("utf-8")
    urls = [loc.text.strip().rstrip('/') for loc in BeautifulSoup(content, 'xml').find_all(re.compile(r'loc', re.I))] if uploaded_file.name.endswith(".xml") else [line.strip().rstrip('/') for line in content.splitlines()]
    unique_urls = list(dict.fromkeys([u for u in urls if u.startswith('http')]))

    if not unique_urls:
        st.warning("有効なURL（httpから始まるURL）が見つかりませんでした。")

    if st.button(f"{len(unique_urls)} ページの並列検品を開始"):
        results = []
        reported_dead, checked_cache = set(), {}
        prog = st.progress(0)
        status_box = st.empty()
        status_box.info("🚀 接続と検品処理を開始しています...")

        with ThreadPoolExecutor(max_workers=2) as executor:
            tasks = {executor.submit(inspect_single_page, u, candidate_models, get_session(), (b_user, b_pass) if b_user else None, reported_dead, checked_cache): u for u in unique_urls}
            for i, future in enumerate(as_completed(tasks)):
                res_data = future.result()
                results.append(res_data)
                prog.progress((i + 1) / len(unique_urls))
                status_box.text(f"完了: {i+1}/{len(unique_urls)} - {res_data['url']}")

        status_box.empty()
        st.success("検品完了！")
        
        html_rows = ""
        for r in results:
            color = "#e74c3c" if "✅" not in r['issue'] else "#333"
            safe_url = html_lib.escape(r['url'])
            formatted_issue = r['issue'].replace('\n', '<br>')
            html_rows += f"<tr><td style='font-size:12px;width:30%;padding:12px;border:1px solid #eee;'><a href='{safe_url}' target='_blank'>{safe_url}</a></td>"
            html_rows += f"<td style='padding:12px;border:1px solid #eee;'><span style='color:{color};white-space:pre-wrap;'>{formatted_issue}</span></td></tr>"
        
        full_html_table = f"""
        <div style="background:#fff; padding:20px; border-radius:10px; box-shadow:0 2px 10px rgba(0,0,0,0.05); overflow-x: auto;">
            <table style="width:100%; border-collapse:collapse; font-family:sans-serif; min-width: 800px;">
                <thead style="background:#3498db; color:#fff;">
                    <tr><th style="padding:12px; text-align:left;">URL</th><th style="padding:12px; text-align:left;">指摘事項</th></tr>
                </thead>
                <tbody>{html_rows}</tbody>
            </table>
        </div>
        """
        st.write("### 🔍 検品結果プレビュー")
        st.write(full_html_table, unsafe_allow_html=True)
        
        download_html = f"<!DOCTYPE html><html><head><meta charset='UTF-8'><style>body{{font-family:sans-serif;padding:20px;background:#f4f7f9;}}table{{width:100%;border-collapse:collapse;background:#fff;}}th,td{{border:1px solid #eee;padding:12px;text-align:left;vertical-align:top;}}th{{background:#3498db;color:#fff;}}</style></head><body><h1>🔍 {sitemap_stem} レポート</h1><table><thead><tr><th>URL</th><th>指摘事項</th></tr></thead><tbody>{html_rows}</tbody></table></body></html>"
        st.download_button(label=f"📄 {report_name} をダウンロード", data=download_html, file_name=report_name, mime="text/html")
