from google.auth.transport.requests import Request as GoogleAuthRequest
from google.auth.transport import requests as google_requests
from flask import Flask, request, jsonify, render_template
from google.auth import default as google_auth_default
from google.auth import impersonated_credentials
from google.oauth2 import service_account
from datetime import datetime, timedelta
from google.cloud import storage
import os
import sys
import requests
import pytz

# Google Cloud Storage setup
BUCKET_NAME = "scanx-thyroid-3d"

# Store credentials globally for signing
_credentials = None
storage_client = None

# Add the db folder to the module search path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'db')))
from db_connection import connect_to_db

# Get absolute base directory of project
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

print(f"--- STARTING FLASK APP FROM: {__file__} ---")
app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static")
)

@app.before_request
def log_request_info():
    print(f"Incoming Request: {request.method} {request.path}")


def _build_storage_client():
    """
    Builds the GCS storage client.

    - LOCAL DEV:   Reads JSON key from GOOGLE_APPLICATION_CREDENTIALS env var
                   (or the hardcoded fallback path).
    - GCP CLOUD RUN: No key file needed. Uses the Service Account attached
                     to the Cloud Run service via Application Default Credentials.
    """
    global _credentials, storage_client

    # --- Try local service account JSON file first ---
    credentials_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip('"').strip("'")

    # Fallback to hardcoded local path for convenience during dev
    if not credentials_path or not os.path.exists(credentials_path):
        credentials_path = r"C:\Latitude_Projects\ScanX\google_thyroid_3d_storage_key.json"

    if os.path.exists(credentials_path):
        # LOCAL DEV PATH: explicit service account JSON
        try:
            print(f"[AUTH] Using local service account JSON: {credentials_path}")
            _credentials = service_account.Credentials.from_service_account_file(
                credentials_path,
                scopes=['https://www.googleapis.com/auth/cloud-platform']
            )
            storage_client = storage.Client(credentials=_credentials)
            print(f"[LOCAL] Storage client ready — SA: {_credentials.service_account_email}")
            return storage_client
        except Exception as e:
            print(f" Failed to load local service account JSON: {e}")
            raise

    else:
        # GCP CLOUD RUN PATH: Application Default Credentials
        # The service account attached to the Cloud Run service is used automatically.
        # No JSON file or env var needed on GCP.
        try:
            print("[AUTH] No local credentials file found — using Application Default Credentials (GCP environment)")
            _credentials, project = google_auth_default(
                scopes=['https://www.googleapis.com/auth/cloud-platform']
            )
            storage_client = storage.Client(credentials=_credentials)
            print(f"GCP] Storage client ready — Project: {project}")
            return storage_client
        except Exception as e:
            print(f"Failed to load Application Default Credentials: {e}")
            raise


def generate_signed_url(file_path):
    """
    Generate a signed URL for a GCS file.

    - LOCAL DEV:     Signs directly using the service account JSON credentials.
    - GCP CLOUD RUN: Signs via IAM impersonation because ADC tokens cannot
                     self-sign. Requires SERVICE_ACCOUNT_EMAIL env var and
                     the 'roles/iam.serviceAccountTokenCreator' IAM role
                     granted to the Cloud Run service account.
    """
    try:
        bucket = storage_client.bucket(BUCKET_NAME)
        blob = bucket.blob(file_path)

        # Check if file exists in GCS
        if not blob.exists():
            print(f"File does not exist in GCS: {file_path}")
            return None

        # --- LOCAL DEV: service account JSON can sign directly ---
        if isinstance(_credentials, service_account.Credentials):
            print(f"[SIGN] Using direct service account signing (local dev)")
            url = blob.generate_signed_url(
                expiration=timedelta(hours=1),
                method="GET",
                version="v4"
            )

        else:
            # --- GCP CLOUD RUN: must sign via IAM API ---
            print(f"[SIGN] Using IAM impersonation signing (GCP Cloud Run)")

            SERVICE_ACCOUNT_EMAIL = os.getenv("SERVICE_ACCOUNT_EMAIL")
            if not SERVICE_ACCOUNT_EMAIL:
                raise ValueError(
                    "SERVICE_ACCOUNT_EMAIL environment variable is not set! "
                    "Set it in your Cloud Run service configuration."
                )


            # Refresh the base credentials first
            auth_request = google_requests.Request()
            _credentials.refresh(auth_request)

            # Create signing-capable credentials via impersonation
            signing_creds = impersonated_credentials.Credentials(
                source_credentials=_credentials,
                target_principal=SERVICE_ACCOUNT_EMAIL,
                target_scopes=['https://www.googleapis.com/auth/cloud-platform'],
                lifetime=300,
            )

            url = blob.generate_signed_url(
                expiration=timedelta(hours=1),
                method="GET",
                version="v4",
                credentials=signing_creds
            )

        print(f"Signed URL generated for: {file_path}")
        print(f"   URL preview: {url[:100]}...")
        return url

    except Exception as e:
        print(f"Error generating signed URL for {file_path}: {e}")
        import traceback
        traceback.print_exc()
        return None


# 🔹 Initialise storage client at startup
storage_client = _build_storage_client()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route('/')
def index():
    return render_template('video_form.html')


@app.route('/video-player', methods=['GET', 'POST'])
def video_player():
    return render_template('video_player.html')

@app.route('/fetch-video', methods=['POST'])
def fetch_video():
    data = request.get_json(silent=True)
    if data is None:
        data = request.form.to_dict()

    first_name = data.get('firstName')
    last_name  = data.get('lastName')
    apptdate   = data.get('apptdate')

    if not first_name or not last_name or not apptdate:
        return jsonify({
            "success": False,
            "message": "All fields are required."
        }), 400

    # Merge first and last name into patient_name in normal and reverse formats
    full_name = f"{first_name.strip()} {last_name.strip()}".upper()  # Convert to uppercase
    reversed_name = f"{last_name.strip()} {first_name.strip()}".upper()  # Convert to uppercase

    # 🔹 Verify appointment exists in the database (using 'dashboard_facts' table and 'study_created_at' as apptdate)
    conn = connect_to_db()
    if not conn:
        return jsonify({
            "success": False,
            "message": "Failed to connect to the database."
        }), 500

    try:
        cursor = conn.cursor()
        query = """
            SELECT * FROM dashboard_facts
            WHERE (UPPER(patient_name) = %s OR UPPER(patient_name) = %s)
              AND study_created_at::DATE = %s;
        """
        print(f"Running query with params: {full_name}, {reversed_name}, {apptdate}")
        cursor.execute(query, (full_name, reversed_name, apptdate))

        user = cursor.fetchone()
        print(f"User found: {user}")
        cursor.close()

        if not user:
            return jsonify({
                "success": False,
                "message": "User not found."
            }), 404

    except Exception as e:
        print(f"Database query error: {e}")
        return jsonify({
            "success": False,
            "message": "Error querying the database."
        }), 500
    finally:
        if conn:
            conn.close()

    # 🔹 Build GCS folder path and list video files
    folder_name_pattern = (
        f"Thyroid_Videos/"
        f"{last_name.strip().upper()}_{first_name.strip().upper()}_{apptdate.replace('-', '')}/"
    )
    print(f"Searching GCS prefix: {folder_name_pattern}")

    try:
        bucket = storage_client.bucket(BUCKET_NAME)
        blobs  = list(bucket.list_blobs(prefix=folder_name_pattern))
        print(f"Found {len(blobs)} object(s) under prefix")

        video_files = []
        for blob in blobs:
            print(f"Processing blob: {blob.name}  size={blob.size}  type={blob.content_type}")

            if not blob.name.endswith('.mp4'):
                continue

            url = generate_signed_url(blob.name)
            if url:
                video_files.append({
                    "fileName":    blob.name.split('/')[-1],
                    "url":         url,
                    "size":        blob.size,
                    "contentType": blob.content_type
                })
            else:
                print(f"Skipping {blob.name} — could not generate signed URL")

        if not video_files:
            return jsonify({
                "success": False,
                "message": f"No videos found in folder: {folder_name_pattern}"
            }), 404

        print(f"Returning {len(video_files)} video URL(s)")
        return jsonify({
            "success":   True,
            "message":   "Videos found.",
            "videoUrls": video_files
        }), 200

    except Exception as e:
        print(f"Error fetching video files: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            "success": False,
            "message": f"Error fetching video files: {str(e)}"
        }), 500
if __name__ == '__main__': 
    port = int(os.environ.get("PORT", 8080)) 
    app.run(host="0.0.0.0", port=port, debug=True)