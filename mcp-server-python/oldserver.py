import os
import sys
import logging
import asyncio
import anyio
import uuid
import datetime
import re
from typing import Optional, Dict, Any
from dotenv import load_dotenv
from pydantic import TypeAdapter

# --- Imports ---
from mcp.server import Server
import mcp.types as types
from mcp.server import Server, NotificationOptions, InitializationOptions

# Starlette
from starlette.applications import Starlette
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from sse_starlette.sse import EventSourceResponse
from starlette.requests import Request

# LlamaParse & LangChain imports
from llama_parse import LlamaParse
from langchain_core.documents import Document
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_pinecone import PineconeVectorStore
from pinecone import Pinecone
from supabase import create_client, Client
import json
import hashlib

# ---------------------------------------------------------
# 0. Setup Logging
# ---------------------------------------------------------
logging.basicConfig(level=logging.INFO, stream=sys.stdout)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------
# 1. Config & State Management
# ---------------------------------------------------------
load_dotenv()

# init Pinecone
pc = Pinecone(api_key=os.getenv("PINECONE_API_KEY"))
index_name = os.getenv("PINECONE_INDEX_NAME")

# init Supabase (เพิ่มใหม่)
SUPABASE_URL = os.getenv("SUPABASE_URL") or os.getenv("NEXT_PUBLIC_SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    logger.error("❌ Supabase Credentials missing (SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)")
    sys.exit(1)

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# Global State
# ⚠️ WARNING: บน Kubernetes ถ้าคุณรันมากกว่า 1 Pod (Replicas > 1)
# ค่า processing_status นี้จะไม่แชร์กันระหว่าง Pod
# แนะนำให้ใช้ Redis หรือ Database เก็บ Status แทนในอนาคต
processing_status: Dict[str, str] = {}

if not os.getenv("GOOGLE_API_KEY") or not os.getenv("LLAMA_CLOUD_API_KEY"):
    logger.error("❌ API Keys missing in .env")
    sys.exit(1)

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
DOCUMENTS_DIR = os.path.join(CURRENT_DIR, "documents")

os.makedirs(DOCUMENTS_DIR, exist_ok=True)

embeddings = GoogleGenerativeAIEmbeddings(model="models/gemini-embedding-001")

vector_store = PineconeVectorStore(
    index_name=index_name,
    embedding=embeddings,
    pinecone_api_key=os.getenv("PINECONE_API_KEY"),
)

# --- 2. SERVER SETUP (CHANGED) ---
# เปลี่ยนจาก FastMCP เป็น Standard Server
server = Server("rag-optimized-server")


# ---------------------------------------------------------
# 2. LlamaParse Builder (แยก config ออกมา)
# ---------------------------------------------------------

# STRICT_OCR_INSTRUCTION = """
# You are a strict OCR/transcription engine.
# Return the content EXACTLY as it appears in the document.
# Do NOT summarize. Do NOT infer or add missing information.
# Do NOT merge rows unless the document clearly indicates it.
# If something is unclear, keep it as-is.
# Preserve numbers, punctuation, and table layout as faithfully as possible.
# Output markdown only.
# """
OCR_FULLPAGE_INSTRUCTION = """
You are an OCR/transcription engine.
Extract ALL visible text, including titles, headers, footers, and notes.
Do NOT summarize or add new information.
Preserve tables and surrounding text.
Output in markdown.
"""


def build_llamaparse_parser(
    *,
    result_type: str = "markdown",
    language: str = "th",
    verbose: bool = False,
    model: str = "gemini-2.5-flash",
    parse_mode: Optional[str] = "parse_page_with_agent",
    high_res_ocr: bool = True,
) -> LlamaParse:
    api_key = os.getenv("LLAMA_CLOUD_API_KEY")
    if not api_key:
        raise RuntimeError("Missing LLAMA_CLOUD_API_KEY in environment")

    # เน้น agent OCR เพียว ๆ
    if parse_mode:
        return LlamaParse(
            api_key=api_key,
            result_type=result_type,
            language=language,
            verbose=verbose,
            model=model,
            parse_mode=parse_mode,
            high_res_ocr=high_res_ocr,

            # กันมโน/กันสรุป
            parsing_instruction=OCR_FULLPAGE_INSTRUCTION,

            # ปิดตัวช่วยตารางที่ชอบเดา
            adaptive_long_table=True,
            outlined_table_extraction=True,
        )

    # ถ้าจะมี fallback ค่อยทำทีหลัง (ตอนนี้ยึด agent เป็นหลัก)
    return LlamaParse(
        api_key=api_key,
        result_type=result_type,
        language=language,
        verbose=verbose,
        use_vendor_multimodal_model=True,
        vendor_multimodal_model_name=model,
        high_res_ocr=high_res_ocr,
    )


# ---------------------------------------------------------
# 3. Background Task Function (เหมือนเดิม)
# ---------------------------------------------------------
async def _background_ingest_task(target_path: str, filename: str, bot_id: str):
    task_key = f"{bot_id}:{filename}"
    try:
        upload_date = datetime.datetime.now().strftime("%Y-%m-%d")
        upload_year = datetime.datetime.now().year
        doc_year = upload_year

        match = re.search(r"\d{4}", filename)
        if match:
            doc_year = int(match.group())

        processing_status[task_key] = "Processing: Parsing with LlamaParse..."
        logger.info(f"⏳ [Background] Started processing: {task_key}")

        #  รอบแรก: Agent OCR
        parser = build_llamaparse_parser(
            result_type="markdown",
            language="th",
            verbose=False,  # debug ค่อย True
            model="gemini-2.5-flash",
            parse_mode="parse_page_with_agent",
            high_res_ocr=True,
        )
        llama_docs = await parser.aload_data(target_path)

        # fallback: multimodal-only (ถ้า agent ว่าง)
        if not llama_docs:
            logger.warning(f"⚠️ [LlamaParse] Agent empty → fallback multimodal: {filename}")
            parser = build_llamaparse_parser(
                result_type="markdown",
                language="th",
                verbose=False,
                model="gemini-2.5-flash",
                parse_mode=None,     # ปิด agent ชัดเจน
                high_res_ocr=True,
            )
            llama_docs = await parser.aload_data(target_path)

        if not llama_docs:
            processing_status[task_key] = "Error: LlamaParse returned empty."
            return

        processing_status[task_key] = "Processing: Chunking..."

        langchain_docs = []
        for doc in llama_docs:
            langchain_docs.append(
                Document(
                    page_content=doc.text,
                    metadata={
                        "source": filename,
                        "bot_id": bot_id,
                        "upload_date": upload_date,
                        "doc_year": doc_year,
                        **(doc.metadata or {}),
                    },
                )
            )

        text_splitter = RecursiveCharacterTextSplitter(chunk_size=2000, chunk_overlap=300)
        splits = text_splitter.split_documents(langchain_docs)

        if not splits:
            processing_status[task_key] = "Error: No text chunks created."
            return

        # =========================================================
        #  Save Chunks to Supabase (เหมือนเดิม)
        # =========================================================
        processing_status[task_key] = "Processing: Saving chunks to DB..."
        try:
            doc_res = (
                supabase.table("documents")
                .select("id")
                .eq("bot_id", bot_id)
                .eq("filename", filename)
                .execute()
            )

            if doc_res.data and len(doc_res.data) > 0:
                document_id = doc_res.data[0]["id"]

                chunks_data = []
                for idx, split in enumerate(splits):
                    chunks_data.append(
                        {
                            "document_id": document_id,
                            "bot_id": bot_id,
                            "chunk_index": idx,
                            "content": split.page_content,
                            "token_count": len(split.page_content) // 4,
                        }
                    )

                if chunks_data:
                    supabase.table("document_chunks").insert(chunks_data).execute()
                    logger.info(f"✅ [Supabase] Saved {len(chunks_data)} chunks to DB for {filename}")
            else:
                logger.warning(f"⚠️ [Supabase] Document record not found for {filename}. Chunks NOT saved.")
        except Exception as db_err:
            logger.error(f"❌ [Supabase Error] Failed to save chunks: {db_err}", exc_info=True)

        # =========================================================
        # Save to Pinecone (เหมือนเดิม)
        # =========================================================
        processing_status[task_key] = "PROCESSING: Saving to Pinecone..."
        await asyncio.to_thread(vector_store.add_documents, documents=splits)

        processing_status[task_key] = f"Completed ({len(splits)} chunks)"
        logger.info(f"✅ [Background] Finished: {task_key}")

    except Exception as e:
        processing_status[task_key] = f"Error: {str(e)}"
        logger.error(f"💥 [Background] Failed {task_key}: {e}", exc_info=True)
    finally:
        if os.path.exists(target_path):
            try:
                os.remove(target_path)
            except OSError:
                pass

# ---------------------------------------------------------
# 4. Tool Definitions (ADAPTED FOR STANDARD SERVER)
# ---------------------------------------------------------

# เราต้องประกาศ Tool Schema แบบ Manual หรือใช้ Helper
# เพื่อความง่าย ผมจะเขียน Handlers แยก แล้ว Map เอาครับ

@server.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="add_pdf_to_knowledge_base",
            description="Ingest PDF with a specific 'bot_id' tag.",
            inputSchema={
                "type": "object",
                "properties": {
                    "filename_or_path": {"type": "string"},
                    "bot_id": {"type": "string", "default": "general"},
                },
                "required": ["filename_or_path"],
            },
        ),
        types.Tool(
            name="check_file_status",
            description="Checks status of a specific file.",
            inputSchema={
                "type": "object",
                "properties": {
                    "filename": {"type": "string"},
                    "bot_id": {"type": "string"},
                },
                "required": ["filename", "bot_id"],
            },
        ),
        types.Tool(
            name="query_knowledge_base",
            description="Searches information specific to a 'bot_id' using Pinecone.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "bot_id": {"type": "string", "default": "general"},
                    "year": {
                        "type": ["integer", "null"], 
                        "description": "Filter documents by specific year (e.g. 2024). Optional."
                    },
                },
                "required": ["query"],
            },
        ),
        types.Tool(
            name="delete_bot",
            description="Helper tool to wipe vectors from Pinecone.",
            inputSchema={
                "type": "object",
                "properties": {
                    "bot_id": {"type": "string"},
                },
                "required": ["bot_id"],
            },
        ),
        types.Tool(
            name="delete_document",
            description="Delete vectors specific to a file from Pinecone.",
            inputSchema={
                "type": "object",
                "properties": {
                    "bot_id": {"type": "string"},
                    "filename": {"type": "string"},
                },
                "required": ["bot_id", "filename"],
            },
        ),
        types.Tool(
            name="check_available_doc_years",
            description="Check which years exist in the documents relevant to the query. Use this BEFORE querying content.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "The topic to check (e.g., 'sales report')"},
                    "bot_id": {"type": "string", "default": "general"},
                },
                "required": ["query"],
            },
        ),
    ]

@server.call_tool()
async def handle_call_tool(
    name: str, arguments: dict | None
) -> list[types.TextContent | types.ImageContent | types.EmbeddedResource]:
    if not arguments:
        arguments = {}

    try:
        if name == "add_pdf_to_knowledge_base":
            result = await add_pdf_to_knowledge_base(**arguments)
            return [types.TextContent(type="text", text=result)]
        
        elif name == "check_file_status":
            result = await check_file_status(**arguments)
            return [types.TextContent(type="text", text=result)]
            
        elif name == "query_knowledge_base":
            result = await query_knowledge_base(**arguments)
            return [types.TextContent(type="text", text=result)]
            
        elif name == "delete_bot":
            result = await delete_bot(**arguments)
            return [types.TextContent(type="text", text=result)]
            
        elif name == "delete_document":
            result = await delete_document(**arguments)
            return [types.TextContent(type="text", text=result)]
        
        elif name == "check_available_doc_years":
            result = await check_available_doc_years(**arguments)
            return [types.TextContent(type="text", text=result)]
            
        else:
            raise ValueError(f"Unknown tool: {name}")

    except Exception as e:
        logger.error(f"Error executing {name}: {e}")
        return [types.TextContent(type="text", text=f"Error: {str(e)}")]

# --- Logic Functions (ถอด Decorator @mcp.tool() ออก) ---

#เช็คว่า Topic นี้มีเอกสารปีไหนบ้าง
async def check_available_doc_years(query: str, bot_id: str = "general") -> str:
    logger.info(f"📅 Checking available years for: '{query}' | Bot ID: '{bot_id}'")
    
    filter_condition = {"bot_id": bot_id}
    
    try:
        # ดึงมาเยอะหน่อย (fetch_k=50) เพื่อดู Metadata แต่ยังไม่ต้องเอาเนื้อหาทั้งหมดมาคิดมาก
        # เราใช้ similarity_search เพื่อดูว่า documents ที่ related ที่สุดมี metadata ปีอะไรบ้าง
        results = vector_store.similarity_search(query, k=20, filter=filter_condition)
        
        if not results:
            return "No documents found for this topic."

        # ดึงปีจาก Metadata และหาค่า Unique
        found_years = set()
        for doc in results:
            # ใน ingestion เราเก็บเป็น int แต่ดึงออกมาเช็คดีๆ
            year = doc.metadata.get("doc_year")
            if year:
                found_years.add(int(year))
        
        if not found_years:
            return "Found documents regarding this topic, but no specific year metadata was tagged."
            
        # เรียงปีจากน้อยไปมาก
        sorted_years = sorted(list(found_years))
        return f"Found documents for the following years: {', '.join(map(str, sorted_years))}"

    except Exception as e:
        logger.error(f"Error checking years: {e}")
        return f"Error checking years: {str(e)}"

async def add_pdf_to_knowledge_base(filename_or_path: str, bot_id: str = "general") -> str:
    # Logic เดิมทั้งหมด
    target_path = filename_or_path
    if not os.path.isabs(filename_or_path) and not os.path.exists(filename_or_path):
        potential_path = os.path.join(DOCUMENTS_DIR, filename_or_path)
        if os.path.exists(potential_path):
            target_path = potential_path

    if not os.path.exists(target_path):
        return f"Error: File not found at {target_path}"

    filename = os.path.basename(target_path)
    task_key = f"{bot_id}:{filename}"

    current_status = processing_status.get(task_key)
    if current_status and "Processing" in current_status:
        return f"⚠️ File '{filename}' is already being processed..."

    processing_status[task_key] = "Queued: Starting upload..."
    logger.info(f"📝 Queued task: {task_key}")
    asyncio.create_task(_background_ingest_task(target_path, filename, bot_id))

    return f"✅ Started processing '{filename}'..."

async def check_file_status(filename: str, bot_id: str) -> str:
    task_key = f"{bot_id}:{filename}"
    return processing_status.get(task_key, "NOT_FOUND")

async def query_knowledge_base(query: str, bot_id: str = "general", year: int = None) -> str:
    # Logic เดิมทั้งหมด
    logger.info(f"🔍 Searching for: '{query}' | Bot ID: '{bot_id}'| Year: {year}")
    filter_condition = {"bot_id": bot_id}

    # ถ้ามีการระบุปี ให้เพิ่มเงื่อนไข Filter (Pinecone filter syntax)
    if year is not None:
        # ใน Ingestion เราแปลงเป็น int แล้ว ("doc_year": int(match.group()))
        # ดังนั้น query ก็ต้องเป็น int หรือ operation เปรียบเทียบ
        filter_condition["doc_year"] = year  # หรือ {"$eq": year} ตาม version ของ langchain wrapper
    #ใช้ mmr ไม่พัง fallback เป็น similarity
    try:
        results = vector_store.max_marginal_relevance_search(query, k=15, fetch_k=50, lambda_mult=0.7, filter=filter_condition)
    except Exception:
        results = vector_store.similarity_search(query, k=10, filter=filter_condition)
    
    if not results:
        msg = f"No info found for Bot ID: {bot_id}."
        if year:
            msg += f"in year {year}"
        return msg + "."
    
    context = ""
    for doc in results:
        source = doc.metadata.get("source", "Unknown")
        doc_year = doc.metadata.get("doc_year", "N/A")
        context += f"\n[Source: {source} | Year: {doc_year}]:\n{doc.page_content}\n"
    return context

async def delete_bot(bot_id: str) -> str:
    logger.info(f"[DELETE OP] Received request to delete bot_id: '{bot_id}'")
    
    try:
        # 1. เชื่อมต่อ Index
        index = pc.Index(os.getenv("PINECONE_INDEX_NAME"))                
        # 2. สั่งลบ
        # หมายเหตุ: Pinecone delete by filter จะไม่ return error แม้จะไม่เจอข้อมูลให้ลบ
        index.delete(filter={"bot_id": {"$eq": bot_id}})
        
        logger.info(f"[DELETE OP] Delete command sent successfully for bot_id: {bot_id}")
        return f"Successfully sent delete command for bot_id: {bot_id}"

    except Exception as e:
        logger.error(f"[DELETE OP] Error deleting vectors: {str(e)}", exc_info=True)
        return f"Error deleting vectors: {str(e)}"

async def delete_document(bot_id: str, filename: str) -> str:
    index = pc.Index(os.getenv("PINECONE_INDEX_NAME"))
    index.delete(filter={"bot_id": {"$eq": bot_id}, "source": {"$eq": filename}})
    return f"Successfully deleted vectors for {filename}"

# ---------------------------------------------------------
# 5. SSE Transport
# ---------------------------------------------------------
#สร้าง Wrapper
class StreamMessage:
    def __init__(self, message):
        self.message = message
        self.metadata = {}

# จัดการ Session (เพราะ SSE ต้องรู้ว่าคุยกับใคร)
class Session:
    def __init__(self):
        # 1. ทิศทาง: Server ส่ง -> Client รับ (สำหรับ SSE)
        # anyio คืนค่า (Send, Receive)
        self.server_write, self.client_read = anyio.create_memory_object_stream(10)

        # 2. ทิศทาง: Client ส่ง -> Server รับ (สำหรับ POST messages)
        # anyio คืนค่า (Send, Receive)
        self.client_write, self.server_read = anyio.create_memory_object_stream(10)

sessions = {}

async def handle_sse(request: Request):
    # 2. สร้าง Session ID ใหม่ทุกครั้งที่ connect
    session_id = uuid.uuid4().hex
    session = Session()
    sessions[session_id] = session
    
    print(f"New connection: {session_id}") # Log ดูว่า connect ไหม

    async def run_server_loop():
        try:
            await server.run(
                session.server_read, 
                session.server_write, 
                InitializationOptions(
                    server_name="rag-optimized-server",
                    server_version="1.0.0",
                    capabilities=server.get_capabilities(
                        notification_options=NotificationOptions(),
                        experimental_capabilities={},
                    ),
                )
            )
        except Exception as e:
            print(f"Server loop error: {e}")

    asyncio.create_task(run_server_loop())

    async def event_generator():
        # 3. [สำคัญมาก] ส่ง endpoint event บอก Client ว่าต้อง POST ไปที่ไหน
        # Client ของ MCP จะรอ event นี้ก่อนถึงจะเริ่มส่ง initialize
        yield {
            "event": "endpoint",
            "data": f"/sse/messages?session_id={session_id}"
        }

        # 4. ส่งข้อมูลปกติ
        async with session.client_read:
            async for message in session.client_read:

                ## กรณีที่ 1: message ถูกห่อมาใน Object (เช่น SessionMessage)
                if hasattr(message, "message"):
                    # ดึงเนื้อในออกมา แล้วแปลงเป็น JSON String
                    json_data = message.message.model_dump_json()
                    yield {
                        "event": "message",
                        "data": json_data
                    }

                ## กรณีที่ 2: เป็น JSONRPCMessage เพียวๆ (เผื่อไว้)
                elif isinstance(message, types.JSONRPCMessage):
                    yield {
                        "event": "message",
                        "data": message.model_dump_json()
                    }

                ## กรณีอื่นๆ
                else:
                    print(f"⚠️ Unknown message type: {type(message)}")
                    # พยายามแปลงเป็น string แต่อาจจะ client error ได้
                    yield {
                        "event": "message",
                        "data": str(message)
                    }

    return EventSourceResponse(event_generator())

async def handle_messages(request: Request):
    session_id = request.query_params.get("session_id")
    session = sessions.get(session_id)
    
    if not session:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    message_data = await request.json()
    
    try:
        # 1. Validate ข้อมูลว่าเป็น JSONRPCMessage หรือไม่ (ใช้ TypeAdapter เพราะเป็น Union)
        adapter = TypeAdapter(types.JSONRPCMessage)
        message_obj = adapter.validate_python(message_data)
        
        # 2. 🟢 Wrap object ด้วย StreamMessage ก่อนส่ง
        # สิ่งที่ส่งไปจะเป็น: StreamMessage -> .message (JSONRPCMessage) -> .root (Request/Response)
        wrapped_message = StreamMessage(message_obj)
        
        await session.client_write.send(wrapped_message)
        
    except Exception as e:
        print(f"Error processing message: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)

    return JSONResponse({"status": "accepted"})

# ---------------------------------------------------------
# 5. App Definition
# ---------------------------------------------------------
routes = [
    Route("/sse", handle_sse, methods=["GET"]),
    Route("/sse/messages", handle_messages, methods=["POST"]),
]

app = Starlette(routes=routes)

# ---------------------------------------------------------
# 6. Entry Point
# ---------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    # รันด้วย uvicorn บน port 8000
    print("Starting Server on http://0.0.0.0:8000")
    uvicorn.run(app, host="0.0.0.0", port=8000)