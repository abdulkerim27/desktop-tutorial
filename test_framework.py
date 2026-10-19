import http.server
import socketserver
import wave
import io
import re
import json
import threading
import urllib.request
import urllib.error

PORT = 8000
SERVER_URL = f"http://127.0.0.1:{PORT}/api/v1/validate-speech-quality"

# ======================================================================
# 1. CORE SERVER MODULE (FROM CHAPTER 68.1 & 73.1 FAILSAFE BASE)
# ======================================================================
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  
DURATION_TOLERANCE_S = 0.5            
MIN_SAMPLE_RATE_HZ = 16000
MAX_BACKGROUND_NOISE_THRESHOLD = 7.0
MIN_ASR_CONFIDENCE_THRESHOLD = 0.60

class AudioScreeningHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Silence standard server logs during automated testing execution
        return

    def do_POST(self):
        if self.path == "/api/v1/validate-speech-quality":
            try:
                content_length_str = self.headers.get('Content-Length')
                if not content_length_str:
                    return self.send_error_response(400, "BAD_REQUEST: Missing Content-Length.")
                
                content_length = int(content_length_str)
                if content_length <= 0 or content_length > (MAX_UPLOAD_BYTES + 1024 * 100):  
                    return self.send_error_response(413, "FILE_TOO_LARGE: Exceeds boundaries.")
                
                raw_body = self.rfile.read(content_length)
                content_type_header = self.headers.get('Content-Type', '')
                if 'multipart/form-data' not in content_type_header:
                    return self.send_error_response(415, "UNSUPPORTED_MEDIA_TYPE: Multipart required.")
                
                boundary_match = re.search(r'boundary=([^;]+)', content_type_header)
                if not boundary_match:
                    return self.send_error_response(400, "BAD_REQUEST: Missing boundary.")
                boundary = b'--' + boundary_match.group(1).encode('utf-8')
                parts = raw_body.split(boundary)
                
                form_data = {}
                file_bytes = b''
                
                for part in parts:
                    if not part or part == b'--\r\n' or part == b'\r\n' or part == b'--':
                        continue
                    if b'\r\n\r\n' in part:
                        header_block, value_block = part.split(b'\r\n\r\n', 1)
                        if value_block.endswith(b'\r\n'):
                            value_block = value_block[:-2]
                        header_text = header_block.decode('utf-8', errors='ignore')
                        
                        if 'name="audio_file"' in header_text:
                            file_bytes = value_block
                        elif 'name="' in header_text:
                            name_match = re.search(r'name="([^"]+)"', header_text)
                            if name_match:
                                form_data[name_match.group(1)] = value_block.decode('utf-8', errors='ignore').strip()

                recording_id = form_data.get('recording_id', '')
                language = form_data.get('language', '')
                dialect_or_region = form_data.get('dialect_or_region', '')
                human_transcription_status = form_data.get('human_transcription_status', '')
                speaker_consent_str = form_data.get('speaker_consent', '').lower()

                if not recording_id or not language or not dialect_or_region:
                    return self.send_error_response(422, "INVALID_INPUT: Empty mandatory fields.")

                if speaker_consent_str != 'true':
                    return self.send_error_response(400, "INVALID_INPUT: Missing consent.")

                if human_transcription_status not in ["pending", "completed"]:
                    return self.send_error_response(422, "INVALID_INPUT: Bad transcription status.")

                try:
                    duration_seconds = float(form_data.get('duration_seconds', 0.0))
                    sample_rate_hz = int(form_data.get('sample_rate_hz', 0))
                    background_noise_score = float(form_data.get('background_noise_score', 0.0))
                    speech_to_text_confidence = float(form_data.get('speech_to_text_confidence', 0.0))
                except ValueError:
                    return self.send_error_response(422, "INVALID_INPUT: Non-numeric metrics.")

                if duration_seconds <= 0 or not (0.0 <= background_noise_score <= 10.0) or not (0.0 <= speech_to_text_confidence <= 1.0):
                    return self.send_error_response(422, "INVALID_INPUT: Out of range.")

                if len(file_bytes) < 12 or file_bytes[:4] != b"RIFF" or file_bytes[8:12] != b"WAVE":
                    return self.send_error_response(415, "INVALID_AUDIO_CONTAINER: Valid WAV signature missing.")

                try:
                    with wave.open(io.BytesIO(file_bytes), "rb") as wav_file:
                        actual_sample_rate = wav_file.getframerate()
                        actual_frames = wav_file.getnframes()
                        actual_duration = actual_frames / float(actual_sample_rate) if actual_sample_rate > 0 else 0.0
                except (wave.Error, EOFError):
                    return self.send_error_response(400, "MALFORMED_WAV_HEADER: Unable to parse WAV.")

                if sample_rate_hz != actual_sample_rate or abs(duration_seconds - actual_duration) > DURATION_TOLERANCE_S:
                    return self.send_error_response(422, "METADATA_MISMATCH: Header fields deviate.")

                review_required = False
                screening_status = "METADATA_ACCEPTED"
                flag_reasons = []

                if background_noise_score > MAX_BACKGROUND_NOISE_THRESHOLD:
                    review_required = True
                    flag_reasons.append("HIGH_BACKGROUND_NOISE")
                if speech_to_text_confidence < MIN_ASR_CONFIDENCE_THRESHOLD:
                    review_required = True
                    flag_reasons.append("LOW_ASR_CONFIDENCE")

                if review_required:
                    screening_status = "REVIEW_REQUIRED"

                response_bytes = json.dumps({
                    "recording_id": recording_id,
                    "review_required": review_required,
                    "screening_status": screening_status,
                    "flagged_reasons": flag_reasons
                }).encode('utf-8')

                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_bytes)))
                self.end_headers()
                self.wfile.write(response_bytes)
            except Exception:
                return self.send_error_response(500, "INTERNAL_SERVER_ERROR")
        else:
            self.send_response(404)
            self.end_headers()

    def send_error_response(self, status_code, message):
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        response = json.dumps({"detail": message}).encode('utf-8')
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

def start_server_node():
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("127.0.0.1", PORT), AudioScreeningHandler) as httpd:
        httpd.serve_forever()

# ======================================================================
# 2. AUTOMATED CLIENT TESTING ENGINE MODULE
# ======================================================================
def generate_mock_wav_bytes(sample_rate=16000, duration=1.0) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(b'\x00' * int(sample_rate * 2 * duration))
    return buffer.getvalue()

def send_test_multipart_request(file_bytes, fields_dict) -> tuple:
    boundary = b'----GitHubCITestBoundaryNode'
    body = b''
    for key, val in fields_dict.items():
        body += b'--' + boundary + b'\r\n'
        body += f'Content-Disposition: form-data; name="{key}"\r\n\r\n{val}\r\n'.encode('utf-8')
    
    body += b'--' + boundary + b'\r\n'
    body += b'Content-Disposition: form-data; name="audio_file"; filename="test.wav"\r\n'
    body += b'Content-Type: audio/wav\r\n\r\n' + file_bytes + b'\r\n'
    body += b'--' + boundary + b'--\r\n'

    req = urllib.request.Request(SERVER_URL, data=body, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary.decode('utf-8')}")
    
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode('utf-8'))

def execute_automated_test_suite():
    print("======================================================================")
    print("LAUNCHING AUTOMATED SPEECH INTEGRATION TEST MATRIX FOR GITHUB CI")
    print("======================================================================\n")

    valid_wav = generate_mock_wav_bytes(sample_rate=16000, duration=1.0)
    base_fields = {
        "recording_id": "rec-101", "speaker_consent": "true", "language": "am",
        "dialect_or_region": "Adama", "duration_seconds": "1.0", "sample_rate_hz": "16000",
        "background_noise_score": "2.5", "speech_to_text_confidence": "0.90", "human_transcription_status": "completed"
    }

    scenarios = [
        ("TEST 1: Valid PCM WAV Ingestion", valid_wav, base_fields, 200, "METADATA_ACCEPTED"),
        ("TEST 2: Explicit High-Noise Flagging", valid_wav, {**base_fields, "background_noise_score": "8.5"}, 200, "REVIEW_REQUIRED"),
