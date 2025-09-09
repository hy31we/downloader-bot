import discord
import os
import re
import asyncio
import aiohttp
import aiofiles
import zipfile
from datetime import datetime
from dotenv import load_dotenv
from flask import Flask
from threading import Thread

# .env 파일 로드
load_dotenv()

# ------------------- ▼ 설정 (CONFIGURATION) ▼ -------------------
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
GOFILE_API_TOKEN = os.getenv("GOFILE_API_TOKEN")
TARGET_REACTION_EMOJI = os.getenv("TARGET_REACTION_EMOJI", "🔒")

# 채널 ID는 정수(int)여야 하므로 변환 과정이 필요합니다.
try:
    TARGET_FORUM_CHANNEL_ID = int(os.getenv("TARGET_FORUM_CHANNEL_ID"))
    TARGET_CHAT_CHANNEL_ID = int(os.getenv("TARGET_CHAT_CHANNEL_ID"))
except (ValueError, TypeError):
    print("오류: .env 파일의 채널 ID가 올바른 숫자인지 확인해주세요.")
    raise SystemExit(1)
# ------------------- ▲ 설정 (CONFIGURATION) ▲ -------------------

# ------------------- ▼ Flask Keep-Alive 설정 ▼ -------------------
# Render와 같은 호스팅 플랫폼에서 봇을 계속 활성 상태로 유지하기 위한 코드입니다.
app = Flask('')

@app.route('/')
def home():
    """웹 서버의 루트 경로로 접속 시 "I'm alive" 메시지를 반환합니다."""
    return "I'm alive"

def run_flask():
    """Flask 웹 서버를 실행합니다."""
    # Render는 'PORT' 환경 변수를 통해 포트를 지정합니다.
    port = int(os.environ.get('PORT', 8080))
    app.run(host='0.0.0.0', port=port)

def keep_alive():
    """웹 서버를 별도의 스레드에서 실행하여 봇의 작동을 방해하지 않도록 합니다."""
    t = Thread(target=run_flask)
    t.start()
# ------------------- ▲ Flask Keep-Alive 설정 ▲ -------------------


GOFILE_API_BASE = "https://api.gofile.io"
GOFILE_UPLOAD_ENDPOINT = "https://upload.gofile.io/uploadfile"

# 디스코드 봇 클라이언트 설정
intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

# --- Helper Functions ---

def create_zip_file(image_paths, zip_filename):
    """
    이미지 파일들을 받아 ZIP 파일로 압축합니다.
    """
    if not image_paths:
        return None
        
    try:
        with zipfile.ZipFile(zip_filename, 'w') as zipf:
            for file_path in image_paths:
                # ZIP 파일 내에 파일 이름만 저장되도록 arcname을 지정합니다.
                zipf.write(file_path, os.path.basename(file_path))
        
        print(f"'{zip_filename}' 파일이 생성되었습니다.")
        return zip_filename
    except Exception as e:
        print(f"ZIP 압축 중 오류 발생: {e}")
        return None

async def _gofile_request(session: aiohttp.ClientSession, method: str, url: str, **kwargs):
    """
    Gofile API 요청 래퍼. Authorization 헤더를 자동으로 추가합니다.
    """
    headers = kwargs.pop("headers", {})
    headers["Authorization"] = f"Bearer {GOFILE_API_TOKEN}"
    try:
        async with session.request(method, url, headers=headers, **kwargs) as resp:
            text = await resp.text()
            print(f"[Gofile] {method} {url} -> {resp.status}: {text[:500]}")
            data = None
            try:
                data = await resp.json()
            except Exception:
                pass
            return resp.status, data or text
    except Exception as e:
        print(f"[Gofile] 요청 오류: {method} {url} - {e}")
        return 0, {"status": "error", "message": str(e)}

async def _ensure_root_and_make_folder(session: aiohttp.ClientSession, folder_name: str):
    """
    계정 루트 폴더를 조회하고, 그 하위에 새 폴더를 생성합니다.
    실패하면 None 반환.
    """
    # 계정 ID 조회
    status, payload = await _gofile_request(session, "GET", f"{GOFILE_API_BASE}/accounts/getid")
    if status != 200 or not isinstance(payload, dict) or payload.get("status") != "ok":
        print("계정 ID 조회 실패, 폴더 잠금 기능을 생략합니다.")
        return None

    account_id = payload.get("data", {}).get("accountId")
    if not account_id:
        print("accountId 누락")
        return None

    # 계정 상세 조회 (루트 폴더 ID 획득)
    status, payload = await _gofile_request(session, "GET", f"{GOFILE_API_BASE}/accounts/{account_id}")
    if status != 200 or not isinstance(payload, dict) or payload.get("status") != "ok":
        print("계정 상세 조회 실패")
        return None

    root_folder_id = payload.get("data", {}).get("rootFolderId") or payload.get("data", {}).get("rootFolder")
    if not root_folder_id:
        print("rootFolderId 누락")
        return None

    # 폴더 생성
    json_body = {"parentFolderId": root_folder_id, "folderName": folder_name}
    status, payload = await _gofile_request(session, "POST", f"{GOFILE_API_BASE}/contents/createFolder", json=json_body)
    if status != 200 or not isinstance(payload, dict) or payload.get("status") != "ok":
        print("폴더 생성 실패")
        return None

    return payload.get("data", {}).get("id") or payload.get("data", {}).get("contentId")

async def upload_to_gofile(session: aiohttp.ClientSession, zip_path: str):
    """
    Gofile에 파일을 업로드하고 다운로드 페이지 링크를 반환합니다.
    """
    if not os.path.exists(zip_path):
        print("ZIP 경로가 존재하지 않습니다.")
        return None

    # 1) 루트 찾고 폴더 생성 (실패 시 None -> 게스트/자동 폴더로 업로드)
    timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    folder_id = await _ensure_root_and_make_folder(session, f"archive_{timestamp}")

    # 2) 업로드 (선택적으로 folderId 포함)
    form = aiohttp.FormData()
    form.add_field("file", open(zip_path, "rb"), filename=os.path.basename(zip_path))
    if folder_id:
        form.add_field("folderId", folder_id)

    status, payload = await _gofile_request(session, "POST", GOFILE_UPLOAD_ENDPOINT, data=form)
    if status != 200 or not isinstance(payload, dict) or payload.get("status") != "ok":
        print("업로드 실패")
        return None

    data = payload.get("data", {})
    
    download_link = data.get("downloadPage") or data.get("pageUrl") or data.get("directLink")

    return download_link

# --- Core Logic ---

def sanitize_filename(name):
    """파일 이름으로 사용할 수 없는 문자를 제거하거나 대체합니다."""
    # Windows 및 Unix 계열 시스템에서 일반적으로 사용할 수 없는 문자 제거
    sanitized = re.sub(r'[\\/*?:"<>|]', "", name)
    # 공백은 밑줄로 대체
    sanitized = sanitized.replace(" ", "_")
    # 너무 길지 않게 자르기 (예: 100자)
    return sanitized[:100]

async def process_thread_and_upload_images(thread: discord.Thread, requester: discord.Member):
    """
    스레드 전체를 스캔하여 이미지를 추출, 다운로드, 압축, 업로드하고 결과를 전송하는 메인 함수
    """
    notification_channel = client.get_channel(TARGET_CHAT_CHANNEL_ID)
    if not notification_channel:
        print(f"오류: ID가 {TARGET_CHAT_CHANNEL_ID}인 채널을 찾을 수 없습니다.")
        return

    # 1. 스레드의 모든 메시지에서 이미지 URL 수집
    status_msg = None
    try:
        status_msg = await notification_channel.send(
            f"요청 감지: `{requester.name}`님. `{thread.name}` 를 스캔하여 다운로드를 시작합니다..."
        )
    except discord.Forbidden:
        print("알림 채널에 메시지를 보낼 권한이 없습니다.")
        return
        
    image_urls = []
    messages = [message async for message in thread.history(limit=None, oldest_first=True)]

    for message in messages:
        # 첨부 파일에서 이미지 찾기
        if message.attachments:
            for attachment in message.attachments:
                if attachment.content_type and attachment.content_type.startswith("image/"):
                    image_urls.append(attachment.url)
        
        # 임베드에서 이미지 찾기
        if message.embeds:
            for embed in message.embeds:
                if embed.image and embed.image.url:
                    image_urls.append(embed.image.url)
                if embed.thumbnail and embed.thumbnail.url:
                    image_urls.append(embed.thumbnail.url)

    if not image_urls:
        await status_msg.edit(content=f"ℹ️ `{thread.name}` 에서 처리할 이미지를 찾지 못했습니다.")
        await asyncio.sleep(10)
        await status_msg.delete()
        return

    # 첫 번째 이미지는 썸네일용으로 저장하고, 다운로드 목록에서는 제외
    thumbnail_url = image_urls[0]
    urls_to_download = image_urls[1:]

    if not urls_to_download:
        await status_msg.edit(content=f"ℹ️ `{thread.name}`에는 다운로드할 추가 이미지가 없습니다 (첫 페이지 제외).")
        await asyncio.sleep(10)
        await status_msg.delete()
        return
    
    print(f"발견된 페이지 수: {len(image_urls)} (다운로드 대상: {len(urls_to_download)})")
    
    try:
        await status_msg.edit(
            content=f"✅ `{requester.name}`님의 요청으로 `{thread.name}` 에서 {len(urls_to_download)}개의 페이지를 감지했습니다 (첫 페이지 제외). 다운로드를 시작합니다..."
        )
    except discord.Forbidden:
        print("알림 채널에 메시지를 보낼 권한이 없습니다.")
        return

    # 2. 임시 폴더 생성 및 이미지 다운로드
    temp_dir = f"temp_{thread.id}_{int(datetime.now().timestamp())}"
    os.makedirs(temp_dir, exist_ok=True)
    downloaded_paths = []
    
    # 스레드 제목으로 ZIP 파일명 설정 (요청사항)
    sanitized_thread_name = sanitize_filename(thread.name)
    zip_filename = f"{sanitized_thread_name}.zip"

    try:
        # 타임아웃 설정 추가
        timeout = aiohttp.ClientTimeout(total=300)  # 5분 타임아웃
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for i, url in enumerate(urls_to_download):
                try:
                    print(f"이미지 다운로드 중: {url}")
                    
                    # URL에서 확장자 추출
                    raw_url = url.split("?")[0]
                    _, ext = os.path.splitext(raw_url)
                    file_extension = ext if ext else ".png"
                    
                    # ▼ [수정된 부분] 파일 번호를 1부터 시작하도록 i+1로 변경
                    filename = os.path.join(temp_dir, f"page_{i+1:03d}{file_extension}")
                    
                    async with session.get(url) as response:
                        if response.status == 200:
                            content = await response.read()
                            async with aiofiles.open(filename, mode='wb') as f:
                                await f.write(content)
                            downloaded_paths.append(filename)
                            print(f"다운로드 완료: {filename}")
                        else:
                            print(f"이미지 다운로드 실패 (상태 코드: {response.status}): {url}")
                except Exception as e:
                    print(f"이미지 다운로드 중 오류 ({url}): {e}")
        
        if not downloaded_paths:
            await status_msg.edit(content="❌ 이미지를 다운로드하는 데 실패했습니다. 작업을 중단합니다.")
            return

        await status_msg.edit(
            content=f"📥 {len(downloaded_paths)}개의 이미지를 모두 다운로드했습니다. ZIP 파일로 압축합니다..."
        )
        
        # 3. ZIP 생성 (Blocking I/O -> 별도 스레드에서 실행)
        loop = asyncio.get_running_loop()
        
        try:
            zip_file = await loop.run_in_executor(
                None, create_zip_file, downloaded_paths, zip_filename
            )
        except Exception as e:
            print(f"ZIP 생성 중 오류: {e}")
            zip_file = None

        if not zip_file:
            await status_msg.edit(content="❌ ZIP 파일을 생성하는 데 실패했습니다. 작업을 중단합니다.")
            return

        await status_msg.edit(
            content=f"🔐 ZIP 파일을 생성했습니다. Gofile에 업로드합니다..."
        )

        # 4. Gofile에 업로드
        async with aiohttp.ClientSession(timeout=timeout) as session:
            final_link = await upload_to_gofile(session, zip_file)

        if not final_link:
            await status_msg.edit(content="❌ Gofile에 파일을 업로드하는 데 실패했습니다. 작업을 중단합니다.")
            return

        # 5. 결과 전송
        embed = discord.Embed(
            title=thread.name,  # 제목을 스레드(포스트) 제목으로 설정
            url=final_link,  # 제목 클릭 시 Gofile 링크로 이동
            description=f"요청자: {requester.mention}\n원본 스레드: [바로가기]({thread.jump_url})",
            color=discord.Color.green(),
            timestamp=datetime.now()
        )
        embed.add_field(name="🔗 Gofile 다운로드 링크", value=final_link, inline=False)
        embed.add_field(name="총 페이지 수", value=f"{len(downloaded_paths)}개", inline=False)
        embed.set_footer(text="다운로드가 성공적으로 완료되었습니다.")
        
        # 스레드의 '원본' 첫 번째 이미지를 썸네일로 설정
        if thumbnail_url:
            embed.set_image(url=thumbnail_url)
        
        await status_msg.delete()
        await notification_channel.send(embed=embed)
        print("작업이 성공적으로 완료되었습니다.")

    except Exception as e:
        print(f"처리 중 예상치 못한 오류 발생: {e}")
        if status_msg:
            try:
                await status_msg.edit(content=f"❌ 처리 중 오류가 발생했습니다: {str(e)}")
            except Exception:
                pass

    finally:
        # 6. 임시 파일 및 폴더 정리
        print("임시 파일을 정리합니다...")
        try:
            for path in downloaded_paths:
                if os.path.exists(path):
                    os.remove(path)
            if os.path.exists(zip_filename):
                os.remove(zip_filename)
            if os.path.isdir(temp_dir):
                os.rmdir(temp_dir)
            print("정리 완료.")
        except Exception as e:
            print(f"파일 정리 중 오류: {e}")

# --- Discord Events ---

@client.event
async def on_ready():
    """봇이 준비되었을 때 실행됩니다."""
    print(f'봇이 성공적으로 로그인했습니다: {client.user}')
    print(f'대상 포럼 채널 ID: {TARGET_FORUM_CHANNEL_ID}')
    print(f'알림 채널 ID: {TARGET_CHAT_CHANNEL_ID}')
    print(f'반응 이모지: {TARGET_REACTION_EMOJI}')
    print('------')

@client.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    """사용자가 반응을 추가했을 때 실행됩니다."""
    # 봇 자신의 반응은 무시
    if payload.user_id == client.user.id:
        return
        
    # DM에서는 member 객체가 없으므로 무시
    if not payload.member:
        return

    print(f"반응 감지: 채널 {payload.channel_id}, 이모지 {payload.emoji}, 사용자: {payload.member.name}")
    
    # 이모지 비교 로직
    emoji_match = False
    
    # 커스텀 이모지인 경우
    if hasattr(payload.emoji, 'id') and payload.emoji.id:
        # 환경변수에서 커스텀 이모지 ID 추출 시도
        if TARGET_REACTION_EMOJI.startswith('<') and TARGET_REACTION_EMOJI.endswith('>'):
            # <:name:id> 형식에서 ID 추출
            try:
                target_emoji_id = int(TARGET_REACTION_EMOJI.split(':')[-1][:-1])
                emoji_match = (payload.emoji.id == target_emoji_id)
                print(f"커스텀 이모지 비교: {payload.emoji.id} vs {target_emoji_id}")
            except (ValueError, IndexError):
                print(f"커스텀 이모지 ID 추출 실패: {TARGET_REACTION_EMOJI}")
        else:
            # 환경변수가 이모지 이름이나 ID만 포함된 경우
            try:
                target_emoji_id = int(TARGET_REACTION_EMOJI)
                emoji_match = (payload.emoji.id == target_emoji_id)
                print(f"이모지 ID 비교: {payload.emoji.id} vs {target_emoji_id}")
            except ValueError:
                emoji_match = (payload.emoji.name == TARGET_REACTION_EMOJI)
                print(f"이모지 이름 비교: {payload.emoji.name} vs {TARGET_REACTION_EMOJI}")
    else:
        # 일반 유니코드 이모지인 경우
        emoji_match = (str(payload.emoji) == TARGET_REACTION_EMOJI)
        print(f"유니코드 이모지 비교: {str(payload.emoji)} vs {TARGET_REACTION_EMOJI}")
    
    print(f"이모지 매치 결과: {emoji_match}")
    
    # 채널이 포럼 내의 스레드인지 확인
    channel_match = False
    thread_channel = None
    try:
        channel = await client.fetch_channel(payload.channel_id)
        
        # 채널이 스레드이고, 그 부모 채널이 타겟 포럼인지 확인
        if isinstance(channel, discord.Thread) and channel.parent_id == TARGET_FORUM_CHANNEL_ID:
            channel_match = True
            thread_channel = channel
            print(f"포럼 스레드 매치: 스레드 {payload.channel_id}, 부모 포럼 {channel.parent_id}")
        else:
            print(f"채널 매치 실패: 현재 채널 {payload.channel_id} (타입: {type(channel)}), 대상 포럼 {TARGET_FORUM_CHANNEL_ID}")
            if hasattr(channel, 'parent_id'):
                print(f"채널 parent_id: {channel.parent_id}")
                
    except Exception as e:
        print(f"채널 정보를 가져오는 중 오류: {e}")
        channel_match = False
    
    print(f"채널 매치 결과: {channel_match}")
    
    # 지정된 포럼 내의 스레드이고, 지정된 이모지인지 확인
    if channel_match and emoji_match and thread_channel:
        print("✅ 조건에 맞는 반응입니다. 스레드 전체 처리를 시작합니다.")
        try:
            # 비동기 작업을 생성하여 실행
            asyncio.create_task(process_thread_and_upload_images(thread_channel, payload.member))
            
        except discord.NotFound:
            print(f"오류: 메시지 또는 채널을 찾을 수 없습니다.")
        except discord.Forbidden:
            print(f"오류: 채널에 접근할 권한이 없습니다.")
        except Exception as e:
            print(f"알 수 없는 오류 발생: {e}")
    else:
        print("❌ 조건에 맞지 않는 반응입니다.")

# --- Run Bot ---
if __name__ == "__main__":
    if not DISCORD_BOT_TOKEN:
        raise ValueError("DISCORD_BOT_TOKEN이 설정되지 않았습니다.")
    if not GOFILE_API_TOKEN:
        raise ValueError("GOFILE_API_TOKEN이 설정되지 않았습니다.")
    if not TARGET_FORUM_CHANNEL_ID or not TARGET_CHAT_CHANNEL_ID:
        raise ValueError("채널 ID가 올바르게 설정되지 않았습니다.")
    
    # keep_alive 함수를 호출하여 웹 서버를 백그라운드에서 실행합니다.
    print("백그라운드에서 웹 서버를 시작합니다...")
    keep_alive()
    
    print("봇을 시작합니다...")
    client.run(DISCORD_BOT_TOKEN)