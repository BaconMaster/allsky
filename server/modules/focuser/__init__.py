import time
import json
import os
import logging
from pathlib import Path
from flask import Blueprint, render_template,  request, jsonify
from modules.auth_utils import web_login_required_or_local
from modules.auth_utils import api_auth_required
from services.allsky import get_allsky_status
from services.motor import motor_action
from services.camera import get_pi_image, get_zwo_image, get_available_cameras
from services.helpers import get_camera_image_details, load_module_config, save_module_config, \
    focus_score_laplacian, star_size_fwhm_proxy
import cv2

logger = logging.getLogger(__name__)

focuser_bp = Blueprint("focuser", __name__)

@focuser_bp.route("/focuser", methods=["GET"])
@web_login_required_or_local
def focuser_page():
    
    cameras = get_available_cameras()
    allsky_status = get_allsky_status()
    image_path, image_url = get_camera_image_details()
      
    return render_template(
        "focuser/home.html",
        title="Focuser Control",
        extra_js=[
            "app/js/konva.min.js",
            "app/js/ajaxpoll.js",            
            "app/js/blowup.js",            
            "app/js/focuser.js",
            "app/js/jquery-gpio.js",
            "app/js/chart.umd.js"
        ],
        status=allsky_status,
        cameras=cameras,
        image_url=image_url,
        time=time.time()
    )
    

#
# Camera control endpoint
#
@focuser_bp.route("/getimage", methods=["POST"])
@api_auth_required("focuser", "update")
def get_image():
    data = request.get_json(silent=True) or {}
    exposure = int(data.get("exposure", 0))
    gain = int(data.get("gain", 0))
    camera = data.get("camera", None)

    camera_details = camera.split('*')
    camera_type = camera_details[0]
    camera_pos = int(camera_details[1])
    camera_name = camera_details[2]
    
    if camera_type == 'zwo':
        result, image_url, exif_data, focus_fwhm, focus_score = get_zwo_image(camera_pos, exposure, gain, camera_name)

    if camera_type == 'pi':
        result, image_url, exif_data, focus_fwhm, focus_score = get_pi_image(exposure, gain, camera_name)

    if result:
        response = jsonify({'status': 'OK', 'url': str(image_url), 'exif': exif_data, 'focus_score': focus_score})
    else:        
        response = jsonify({'status': 'FAILED'})
    
    return response
    
#
# End Camera control endpoint
# 

#
# Allsky's own latest image, for focusing while Allsky is running
#
_allsky_image_cache = {"key": None, "result": None}

def _allsky_image_path() -> Path:
    current_dir = os.environ.get("ALLSKY_CURRENT_DIR") or \
        str(Path(os.environ.get("ALLSKY_HOME", "~")) / "tmp" / "current_images")
    filename = "image.jpg"
    settings_file = os.environ.get("ALLSKY_SETTINGS_FILE")
    if settings_file:
        try:
            filename = json.loads(Path(settings_file).read_text()).get("filename") or filename
        except (OSError, ValueError):
            logger.warning("Could not read the image file name from %s", settings_file)
    return Path(current_dir).expanduser() / filename

@focuser_bp.route("/allskyimage", methods=["GET"])
@api_auth_required("focuser", "read")
def allsky_image():
    """
    Score the newest image Allsky saved, without touching the camera.

    The score is worked out on the middle half of the image, so overlay text
    near the edges (time, Focus Mode's metric) doesn't change it.  It is cached
    until Allsky saves a new image.
    """
    path = _allsky_image_path()
    try:
        st = path.stat()
    except OSError:
        return jsonify({"status": "FAILED", "error": f"No Allsky image yet ({path})"})
    key = (st.st_mtime_ns, st.st_size)
    if _allsky_image_cache["key"] == key:
        return jsonify(_allsky_image_cache["result"])

    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        # Allsky may be writing the file right now; try again on the next poll.
        return jsonify({"status": "FAILED", "error": "Allsky's image is being updated"})
    h, w = image.shape[:2]
    middle = cv2.cvtColor(image[h // 4: h - h // 4, w // 4: w - w // 4], cv2.COLOR_BGR2GRAY)
    focus_score = focus_score_laplacian(middle)
    focus_fwhm = star_size_fwhm_proxy(middle, roi_win=64)

    image_path, image_url = get_camera_image_details("allsky-latest.jpg")
    cv2.imwrite(str(image_path), image)

    result = {
        "status": "OK",
        "url": image_url,
        "mtime": st.st_mtime,
        "focus_score": focus_score,
        "focus_fwhm": None if focus_fwhm != focus_fwhm else focus_fwhm,  # NaN -> None
    }
    _allsky_image_cache.update(key=key, result=result)
    return jsonify(result)

#
# Motor control endpoint
#    
@focuser_bp.route("/move", methods=["POST"])
@api_auth_required("focuser", "update")
def focuser_move():
    data = request.get_json(silent=True) or {}
    direction = str(data.get("direction", "in")).lower()
    if direction not in ("in", "out"):
        return jsonify({"ok": False, "error": "direction must be 'in' or 'out'"}), 400
    try:
        steps = int(data.get("steps", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "steps must be a whole number"}), 400
    if steps < 0:
        return jsonify({"ok": False, "error": "steps can't be negative"}), 400
    speed = data.get("speed", "slow")
    # Moves finish in the approach direction to take out the backlash.  The backlash
    # calibration turns that off, because it needs to see the play.
    compensate = data.get("compensate", True) not in (False, "false", "0", 0)

    motor_action('a4988', 'move', direction, steps, speed, compensate)
    return jsonify('ok')

@focuser_bp.route("/enable", methods=["GET"])
@api_auth_required("focuser", "update")
def focuser_enable():
    motor_action('a4988', 'enable')    
    return jsonify('ok')

@focuser_bp.route("/disable", methods=["GET"])
@api_auth_required("focuser", "update")
def focuser_disable():
    motor_action('a4988', 'disable')
    return jsonify('ok')

@focuser_bp.route("/settings", methods=["GET", "POST"])
@api_auth_required("focuser", "update")
def focuser_settings():
    FOCUSER_SETTINGS_FILE = Path(os.environ.get('ALLSKY_CONFIG', '~')) / 'server.json'
    try:
        if request.method == 'GET':
            config = load_module_config('focuser')
            return jsonify({"ok": True, "settings": config})

        elif request.method == 'POST':
            data = request.get_json(silent=True)
            if not data:
                return jsonify({"ok": False, "error": "No JSON body provided"}), 400

            # Basic validation
            if "type" not in data or "pins" not in data:
                return jsonify({"ok": False, "error": "Invalid format"}), 400

            try:
                backlash = int(data.get("backlash", 0))
            except (TypeError, ValueError):
                backlash = -1
            if backlash < 0:
                return jsonify({"ok": False, "error": "Backlash must be 0 or a positive whole number of steps"}), 400
            data["backlash"] = backlash
            if data.get("approach", "in") not in ("in", "out"):
                return jsonify({"ok": False, "error": "Approach direction must be 'in' or 'out'"}), 400
            if data.get("step_type", "half") not in ("half", "full"):
                return jsonify({"ok": False, "error": "Step type must be 'half' or 'full'"}), 400

            save_module_config('focuser', data)
            return jsonify({"ok": True, "saved": True})

    except Exception as e:
        logger.exception("Focuser settings request failed")
        return jsonify({"ok": False, "error": str(e)}), 500


#
# End Motor control endpoint
#
