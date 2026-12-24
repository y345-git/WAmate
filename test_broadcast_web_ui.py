import io
import json
import time
import base64
from pathlib import Path
import openpyxl

from bot.database import DatabaseManager
from bot.whatsapp_client import WhatsAppBot
from bot.web_ui import WebUIServer, _generate_excel_workbook, _parse_excel_workbook
from bot.utils import clean_recipient_jid
from neonize.proto.Neonize_pb2 import JID


class MockNeonizeClient:
    def __init__(self):
        self.sent_messages = []
        self.sent_images = []
        self.sent_documents = []

    def send_message(self, to, message):
        # Strict whatsmeow assertion
        if hasattr(to, "Device") and to.Device != 0:
            raise Exception("message recipient must be a user JID with no device part")
        msg_idx = len(self.sent_messages) + 1
        self.sent_messages.append({"to": to, "message": message})
        class Resp:
            ID = f"MOCK_MSG_{msg_idx}"
        return Resp()

    def send_image(self, to, file, caption=""):
        if hasattr(to, "Device") and to.Device != 0:
            raise Exception("message recipient must be a user JID with no device part")
        self.sent_images.append({"to": to, "file": file, "caption": caption})
        class Resp:
            ID = "MOCK_IMG_ID"
        return Resp()

    def send_document(self, to, file, filename="", mimetype="", caption=""):
        if hasattr(to, "Device") and to.Device != 0:
            raise Exception("message recipient must be a user JID with no device part")
        self.sent_documents.append({"to": to, "file": file, "filename": filename})
        class Resp:
            ID = "MOCK_DOC_ID"
        return Resp()


def test_all():
    print("=" * 60)
    print("TEST SUITE: Role-based Broadcast, Scheduling & Web UI Endpoints")
    print("=" * 60)

    db_path = Path("./data/test_broadcast_ui.db")
    if db_path.exists():
        db_path.unlink()
    db = DatabaseManager(db_path)

    # Mock WhatsApp bot client
    mock_neonize = MockNeonizeClient()
    bot = WhatsAppBot(Path("./data/test_session.db"), db, gemini=None, command_prefix="!ask")
    bot.client = mock_neonize
    # Set companion device JID (Device = 3) to test device-stripping
    bot.my_jid = JID(User="919876543210", Device=3, Server="s.whatsapp.net")
    bot.my_user_number = "919876543210"
    bot.my_canonical_jid = "919876543210@s.whatsapp.net"
    bot.my_non_ad_jid = clean_recipient_jid(bot.my_jid)

    # 1. Test Send to WA (Regression prevention for user bug)
    print("\n1. Testing 'Send to WA' with companion device JID...")
    db.insert_message(
        msg_id="W1",
        chat_jid="919876543210@s.whatsapp.net",
        chat_name="Self",
        sender_jid="919876543210:3@s.whatsapp.net",
        sender_name="Self",
        text="Thermal paste aahe ky ?",
        timestamp=int(time.time()),
        is_from_me=True,
    )
    ok, detail = bot.send_media_by_id_to_self("W1")
    assert ok is True, f"Send to WA failed: {detail}"
    assert len(mock_neonize.sent_messages) == 1
    dest = mock_neonize.sent_messages[0]["to"]
    assert dest.Device == 0, f"Expected dest.Device==0, got {dest.Device}"
    print("   [OK] Send to WA successfully sent with clean non-AD JID (Device=0).")

    # 2. Test Roles and Entity assignments
    print("\n2. Testing Roles CRUD and Entity assignments...")
    db.add_role("VIP", "#f59e0b")
    db.add_role("Clients", "#3b82f6")
    roles = db.get_roles()
    role_names = [r["name"] for r in roles]
    assert "VIP" in role_names and "Clients" in role_names
    for r in roles:
        assert "count" in r and "assigned_count" in r, "Roles must return count and assigned_count"

    c1 = "919000000001@s.whatsapp.net"
    c2 = "919000000002@s.whatsapp.net"
    g1 = "120363000000001@g.us"

    db.upsert_contact(jid=c1, name="Alice VIP", phone_number="919000000001")
    db.upsert_contact(jid=c2, name="Bob Client", phone_number="919000000002")
    db.upsert_contact(jid=g1, name="VIP Investors Group", is_group=True)

    db.set_entity_roles(c1, ["VIP"])
    db.set_entity_roles(c2, ["Clients"])
    db.set_entity_roles(g1, ["VIP"])

    vip_both = db.lookup_recipients_by_roles(["VIP"], target_audience="both")
    assert len(vip_both) == 2, f"Expected 2 VIPs, got {len(vip_both)}"
    vip_contacts = db.lookup_recipients_by_roles(["VIP"], target_audience="contacts")
    assert len(vip_contacts) == 1 and vip_contacts[0]["jid"] == c1
    vip_groups = db.lookup_recipients_by_roles(["VIP"], target_audience="groups")
    assert len(vip_groups) == 1 and vip_groups[0]["jid"] == g1

    # Verify lookup with NO roles selected returns all in audience (Fix for user issue)
    all_both = db.lookup_recipients_by_roles([], target_audience="both")
    assert len(all_both) >= 3, f"Expected at least 3 recipients for audience=both with no roles, got {len(all_both)}"
    all_contacts = db.lookup_recipients_by_roles([], target_audience="contacts")
    assert len(all_contacts) >= 2, f"Expected at least 2 contacts for audience=contacts, got {len(all_contacts)}"
    all_groups = db.lookup_recipients_by_roles([], target_audience="groups")
    assert len(all_groups) >= 1, f"Expected at least 1 group for audience=groups, got {len(all_groups)}"

    # Verify list_entities_with_roles returns dictionary structure
    list_res = db.list_entities_with_roles(is_group=True)
    assert isinstance(list_res, dict) and "items" in list_res and "total" in list_res
    assert list_res["total"] >= 1
    print("   [OK] Role assignment and audience filtering work accurately.")

    # 3. Test Broadcast sending with {name} personalization
    print("\n3. Testing Broadcast message dispatch with {name} personalization...")
    mock_neonize.sent_messages.clear()
    targets = [{"jid": c1, "name": "Alice"}, {"jid": g1, "name": "Investors"}]
    res = bot.send_broadcast_message(
        recipients=targets,
        message="Hello {name}! Important announcement for *VIPs*",
        min_delay=0.01,
        max_delay=0.02,
    )
    assert res["total"] == 2
    assert res["sent"] == 2
    assert res["failed"] == 0
    assert "Hello Alice!" in mock_neonize.sent_messages[0]["message"]
    assert "Hello Investors!" in mock_neonize.sent_messages[1]["message"]
    print("   [OK] {name} personalization dynamically verified.")

    db.record_campaign_history(
        campaign_type="Instant Broadcast",
        message="Hello {name}! Important announcement for *VIPs*",
        attachment_path="",
        attachment_filename="",
        roles=["VIP"],
        target_audience="both",
        recipients_count=res["total"],
        sent_count=res["sent"],
        failed_count=res["failed"],
        duration_sec=res["duration"],
        started_at=res["started_at"],
        finished_at=res["finished_at"],
        logs=res["logs"],
    )
    history = db.get_campaign_history()["items"]
    assert len(history) == 1
    assert history[0]["sent_count"] == 2
    print("   [OK] Broadcast dispatch and history recording verified.")

    # 4. Test Scheduled Campaigns & status="all" querying
    print("\n4. Testing Scheduled Campaign creation, status=all query and trigger...")
    camp_id = db.create_scheduled_campaign(
        message="Scheduled reminder for {name}",
        scheduled_time="2026-11-14T12:00",
        scheduled_ts=int(time.time()) - 10,  # Already due
        target_audience="contacts",
        roles=["Clients"],
    )
    # Verify get_scheduled_campaigns(status="all") returns this pending campaign
    all_camps = db.get_scheduled_campaigns(status="all")
    assert len(all_camps) >= 1, "get_scheduled_campaigns(status='all') must return campaigns"
    assert any(c["id"] == camp_id for c in all_camps)

    due = db.get_due_scheduled_campaigns()
    assert len(due) >= 1 and due[0]["id"] == camp_id

    # Trigger campaign
    bot.dispatch_scheduled_campaign(camp_id)
    c_updated = db.get_scheduled_campaign(camp_id)
    assert c_updated["status"] == "sent"
    assert c_updated["sent_count"] == 1

    # Verify cancel and delete on string ID
    camp_id2 = db.create_scheduled_campaign(
        message="Future test",
        scheduled_time="2026-11-20T10:00",
        scheduled_ts=int(time.time()) + 100000,
        target_audience="all",
    )
    assert db.cancel_scheduled_campaign(camp_id2) is True
    assert db.delete_scheduled_campaign(camp_id2) is True

    # Test Recurring campaign (daily)
    rec_camp_id = db.create_scheduled_campaign(
        message="Daily standup for {name}",
        scheduled_time="2026-11-14T09:00:00",
        scheduled_ts=int(time.time()) - 30,
        target_audience="contacts",
        roles=["VIP"],
        recurrence_type="daily",
        recurrence_interval=1,
    )
    rec_camp = db.get_scheduled_campaign(rec_camp_id)
    assert rec_camp["recurrence_type"] == "daily"
    # Dispatch recurring campaign
    bot.dispatch_scheduled_campaign(rec_camp_id)
    rec_camp_after = db.get_scheduled_campaign(rec_camp_id)
    assert rec_camp_after["status"] == "pending", "Recurring campaign must remain pending for next run"
    assert rec_camp_after["scheduled_ts"] > int(time.time()), "Recurring campaign scheduled_ts must be advanced to future"
    print("   [OK] Recurring campaign execution, recurrence advancement, and queue state verified.")

    # 5. Test Excel Export and Import
    print("\n5. Testing Excel Workbook export and import...")
    export_data = db.export_workbook_data()
    xlsx_bytes = _generate_excel_workbook(export_data)
    assert len(xlsx_bytes) > 2000, "XLSX file bytes too small"

    # Verify openpyxl can read it
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
    assert "Roles" in wb.sheetnames
    assert "Contacts" in wb.sheetnames
    assert "Groups" in wb.sheetnames

    # Test parse and import
    parsed = _parse_excel_workbook(xlsx_bytes)
    assert len(parsed["roles"]) >= 2
    assert len(parsed["contacts"]) >= 2
    assert len(parsed["groups"]) >= 1

    counts = db.import_workbook_data(parsed, mode="merge")
    assert counts["roles"] >= 2
    print("   [OK] Excel export and import round-trip verified.")

    # 6. Test Saved Contacts Filter & Active Broadcast Progress
    print("\n6. Testing Saved Contacts Filter & Active Broadcast Progress...")
    # Insert dummy contacts: saved contact, unsaved raw phone, companion device, and @lid
    db.upsert_contact(jid="919999999001@s.whatsapp.net", name="Saved Friend", phone_number="919999999001")
    db.upsert_contact(jid="919999999002@s.whatsapp.net", name="+91 99999 99002", phone_number="919999999002")  # Unsaved raw phone
    db.upsert_contact(jid="919999999003:34@s.whatsapp.net", name="Companion Device", phone_number="919999999003") # Device JID
    db.upsert_contact(jid="111222333444@lid", name="LID Person", phone_number="919999999004")                  # LID JID

    # Test list_entities_with_roles with is_group=False
    saved_contacts_res = db.list_entities_with_roles(is_group=False, search="999999900")
    matching_jids = [c["jid"] for c in saved_contacts_res["items"]]
    assert "919999999001@s.whatsapp.net" in matching_jids, "Saved contact must be listed"
    assert "919999999002@s.whatsapp.net" not in matching_jids, "Unsaved raw phone formatted contact must be filtered out"
    assert "919999999003:34@s.whatsapp.net" not in matching_jids, "Companion device JID must be filtered out"
    assert "111222333444@lid" not in matching_jids, "LID JID must be filtered out"

    # Test active_broadcast_progress state after sending broadcast
    prog = bot.active_broadcast_progress
    assert "status" in prog and "total" in prog and "percent" in prog
    assert prog["status"] == "complete"
    assert prog["percent"] == 100

    # Test that broadcast messages are persisted in messages table
    sent_in_db = db.get_chat_history("919000000001@s.whatsapp.net", limit=5)
    assert len(sent_in_db) > 0, "Broadcast messages must be recorded in local messages table"
    assert sent_in_db[0]["is_from_me"] == 1
    print("   [OK] Saved contacts filtering, message persistence, and live progress state verified.")

    # 7. Test In-depth Campaign History and Preview
    print("\n7. Testing In-depth Campaign History details and Audience Preview...")
    hist = db.get_campaign_history()
    assert hist["total"] > 0, "History records should exist"
    first_hist = hist["items"][0]
    assert "started_at" in first_hist and first_hist["started_at"] > 0, "started_at must be populated"
    assert "finished_at" in first_hist and first_hist["finished_at"] >= first_hist["started_at"], "finished_at must be >= started_at"
    assert "duration_sec" in first_hist and first_hist["duration_sec"] >= 0, "duration_sec must be non-negative"
    assert "logs" in first_hist and isinstance(first_hist["logs"], list), "logs must be a list"
    assert len(first_hist["logs"]) > 0, "logs should contain per-recipient records"
    log_entry = first_hist["logs"][0]
    assert "status" in log_entry and "jid" in log_entry, "log entry must have status and jid"
    print("   [OK] In-depth campaign history (started_at, finished_at, duration_sec, logs) verified.")

    # Test audience preview query
    vip_preview = db.lookup_recipients_by_roles(roles=["VIP"], target_audience="both")
    assert any(r["jid"] == c1 for r in vip_preview), "Alice (VIP) must be in preview"
    print("   [OK] Broadcast recipients preview query accurately resolves targeted entities.")

    # 8. Test Daily Morning Executive Digest
    print("\n8. Testing Daily Morning Executive Digest generation and self-chat dispatch...")
    # Add dummy incoming messages in the past 24 hours
    now_ts = int(time.time())
    db.insert_message(
        msg_id="DIGEST_MSG_1",
        chat_jid="919000000001@s.whatsapp.net",
        chat_name="Alice VIP",
        sender_jid="919000000001@s.whatsapp.net",
        sender_name="Alice",
        text="Could you please send the Q4 financial report?",
        timestamp=now_ts - 3600,
        is_from_me=False,
    )
    db.insert_message(
        msg_id="DIGEST_MSG_2",
        chat_jid="120363000000001@g.us",
        chat_name="Investors",
        sender_jid="919000000002@s.whatsapp.net",
        sender_name="Bob",
        text="Urgent meeting @919876543210 please check your schedule",
        timestamp=now_ts - 1800,
        is_from_me=False,
    )

    digest_window = db.get_digest_activity_window(lookback_hours=24, my_user_number="919876543210")
    assert digest_window["total_messages"] >= 2, "Digest activity window must collect recent incoming messages and mentions"
    assert len(digest_window["mentions"]) >= 1, "Mention of user must be collected"

    # Mock gemini for bot client
    class MockGemini:
        def generate_morning_digest(self, data):
            return "🌅 *WAmate Morning Executive Digest*\n• Urgent inquiry from Alice\n• Mention in Investors group"

    bot.gemini = MockGemini()
    prev_sent = len(mock_neonize.sent_messages)
    ok, digest_text = bot.generate_and_send_morning_digest(force=True)
    assert ok is True, f"Digest generation failed: {digest_text}"
    assert len(mock_neonize.sent_messages) == prev_sent + 1, "Digest message must be sent to self-chat"
    last_sent = mock_neonize.sent_messages[-1]
    assert last_sent["to"].Device == 0, "Self-chat digest recipient must have clean Device=0"
    assert "Morning Executive Digest" in last_sent["message"]
    print("   [OK] Daily Morning Executive Digest activity window & self-chat dispatch verified.")

    # 9. Test Semantic Concept Search Candidate Retrieval
    print("\n9. Testing Semantic / Concept Search candidate retrieval and RAG integration...")
    sem_candidates = db.get_semantic_search_candidates("What did Alice say about the financial report?")
    assert len(sem_candidates) >= 1, "Semantic candidate retrieval must match relevant context"
    assert any("financial report" in c["text"].lower() for c in sem_candidates)
    print("   [OK] Semantic candidates successfully retrieved with conceptual query tokenization.")

    # 10. Test Search-Safe Media Compression & Deduplicated Path Updates
    print("\n10. Testing Search-Safe Media Compression (images + DB sync + search integrity)...")
    from bot.media_compressor import MediaCompressionManager, compress_image_file, is_pillow_available, is_ffmpeg_available, compress_video_file
    comp_dir = Path("./data/test_compress_downloads")
    if comp_dir.exists():
        import shutil
        shutil.rmtree(comp_dir)
    comp_dir.mkdir(parents=True, exist_ok=True)

    if is_pillow_available():
        import os
        from PIL import Image
        # Create a realistic high-res noisy PNG photo (>2 MB) so compression ratio is genuinely tested
        img = Image.frombytes("RGB", (2000, 1500), os.urandom(2000 * 1500 * 3))
        raw_img_path = comp_dir / "IMG_RECEIPT_1_receipt.png"
        img.save(raw_img_path, format="PNG")
        orig_sz = raw_img_path.stat().st_size

        # Insert TWO deduplicated messages referencing the exact same file + OCR cache
        db.insert_message(
            msg_id="IMG_RECEIPT_1",
            chat_jid="919000000001@s.whatsapp.net",
            chat_name="Alice VIP",
            sender_jid="919000000001@s.whatsapp.net",
            sender_name="Alice",
            text="Quarterly receipt invoice total 4500",
            timestamp=now_ts - 120,
            is_from_me=False,
            media_type="image",
            media_filename="receipt_invoice_q4.png",
            media_mimetype="image/png",
            media_size=orig_sz,
        )
        db.update_message_local_path("IMG_RECEIPT_1", str(raw_img_path), media_hash="HASH_RCPT_1")
        db.save_ocr_cache("IMG_RECEIPT_1", "INVOICE #9981 TOTAL INR 4500 GST PAID", mimetype="image/png")

        db.insert_message(
            msg_id="IMG_RECEIPT_2",
            chat_jid="919000000002@s.whatsapp.net",
            chat_name="Bob Client",
            sender_jid="919000000002@s.whatsapp.net",
            sender_name="Bob",
            text="Forwarded copy of receipt",
            timestamp=now_ts - 60,
            is_from_me=False,
            media_type="image",
            media_filename="receipt_copy.png",
            media_mimetype="image/png",
            media_size=orig_sz,
        )
        db.update_message_local_path("IMG_RECEIPT_2", str(raw_img_path), media_hash="HASH_RCPT_1")

        # Run batch compression manager
        mgr = MediaCompressionManager(db, downloads_dir=comp_dir)
        sync_res = mgr.run_sync(scope="images")
        assert sync_res["compressed"] == 1, f"Expected 1 distinct image compressed, got {sync_res}"
        assert sync_res["saved_bytes"] > 0, "Expected positive space savings"

        # Verify BOTH deduplicated rows now point to the smaller compressed JPEG
        r1 = db.get_message_raw("IMG_RECEIPT_1")
        r2 = db.get_message_raw("IMG_RECEIPT_2")
        assert r1["local_path"] == r2["local_path"], "Deduped rows must stay linked to the same compressed file"
        assert r1["local_path"].endswith(".jpg"), f"Expected JPEG output, got {r1['local_path']}"
        assert Path(r1["local_path"]).is_file(), "Compressed file must exist on disk"
        assert not raw_img_path.exists(), "Original uncompressed file should be cleaned up after replacement"
        assert r1["filename"] == "receipt_invoice_q4.png", "Original media_filename MUST stay untouched for search!"
        assert r1["mimetype"] == "image/jpeg"
        assert r1["size"] < orig_sz

        # Verify FTS5 & OCR search still find the image cleanly
        fts_hits = db.search_messages_web(query="receipt invoice 4500")
        assert any(h["id"] == "IMG_RECEIPT_1" for h in fts_hits), "FTS5 caption search must still work"
        ocr_hits = db.search_messages_web(query="9981 GST")
        assert any(h["id"] == "IMG_RECEIPT_1" for h in ocr_hits), "OCR search must still work after compression"
        print(f"   [OK] Image compressed {orig_sz/1024:.1f} KB -> {r1['size']/1024:.1f} KB; dedup, filename & FTS5/OCR search intact.")

        # Test alpha transparency preservation (RGBA PNG -> WebP)
        alpha_im = Image.new("RGBA", (1200, 1200), (20, 120, 200, 128))
        alpha_path = comp_dir / "IMG_ALPHA_logo.png"
        # Draw textured lines so file exceeds min_kb easily
        apx = alpha_im.load()
        for x in range(0, 1200, 3):
            for y in range(0, 1200, 3):
                apx[x, y] = ((x * 5) % 256, (y * 7) % 256, (x + y) % 256, 180 if (x + y) % 2 == 0 else 40)
        alpha_im.save(alpha_path, format="PNG")
        alpha_res = compress_image_file(alpha_path, min_kb=10)
        if alpha_res["compressed"]:
            assert alpha_res["new_path"].endswith(".webp"), "Transparent PNG should preserve alpha via WebP"
            print("   [OK] Transparent RGBA image preserved alpha via WebP.")
    else:
        print("   [SKIP] Pillow not installed.")

    # Clean up temp compression directory
    import shutil
    shutil.rmtree(comp_dir, ignore_errors=True)

    # 11. Test WhatsApp Connection Status & Auto-Relogin State Tracking
    print("\n11. Testing WhatsApp connection status & QR/logout state tracking...")
    qr_uri = bot._make_qr_svg_data_uri("2@mock-qr-payload-test-123456")
    assert qr_uri.startswith("data:image/svg+xml;base64,"), "QR SVG data URI must be inline base64 SVG"

    bot._set_connection_state(status="connected", is_logged_in=True, is_connected=True, phone_number="919876543210", push_name="Tester")
    st_conn = bot.get_connection_status()
    assert st_conn["status"] == "connected" and st_conn["is_connected"] is True

    # Simulate LoggedOutEv
    class FakeLoggedOutEv:
        Reason = 2  # LOGGED_OUT
    reason_txt = bot._format_logout_reason(FakeLoggedOutEv())
    assert "logged out" in reason_txt.lower(), f"Unexpected logout reason text: {reason_txt}"
    bot._set_connection_state(status="logged_out", is_logged_in=False, is_connected=False, logged_out_reason=reason_txt, logout_event_seq=1)
    st_out = bot.get_connection_status()
    assert st_out["status"] == "logged_out" and st_out["is_logged_in"] is False and st_out["logout_event_seq"] == 1

    bot._set_connection_state(status="qr_required", qr_data="2@qr", qr_svg_data_uri=qr_uri, is_logged_in=False, is_connected=False)
    st_qr = bot.get_connection_status()
    assert st_qr["status"] == "qr_required" and st_qr["has_qr"] is True

    # Test live Web UI HTTP endpoints (/api/wa/status & /api/media/compress/status)
    import urllib.request
    ui = WebUIServer(db=db, host="127.0.0.1", port=0, bot_client=bot, downloads_dir=comp_dir)
    assert ui.start() is True
    try:
        actual_port = ui._server.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{actual_port}/api/wa/status", timeout=5) as resp:
            wa_payload = json.loads(resp.read().decode("utf-8"))
            assert wa_payload["status"] == "qr_required"
            assert wa_payload["qr_svg_data_uri"].startswith("data:image/svg+xml;base64,")
        with urllib.request.urlopen(f"http://127.0.0.1:{actual_port}/api/media/compress/status", timeout=5) as resp:
            cmp_payload = json.loads(resp.read().decode("utf-8"))
            assert "capabilities" in cmp_payload and "pending_counts" in cmp_payload
    finally:
        ui.stop()
    print("   [OK] Connection status, logout reason decoding, QR SVG & live Web UI endpoints verified.")

    # Clean up test database
    if db_path.exists():
        db_path.unlink()

    print("\n" + "=" * 60)
    print("ALL BROADCAST, SCHEDULING, ROLES & EXCEL TESTS PASSED!")
    print("=" * 60)


if __name__ == "__main__":
    test_all()
