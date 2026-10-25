"""One webcam frame on request, for the model's <look/> (protocol.py): only when the model asks, never continuously,
local only, and logged. Off unless the session is given a Camera.

    cam = Camera()                      # /dev/video0 through ffmpeg (v4l2)
    cam = Camera(image='desk.jpg')      # a still image instead of the device (tests)
    jpeg = cam.capture()                # -> JPEG bytes, or None if the device can't be read
"""
import base64
import subprocess
import time
from pathlib import Path


class Camera:
    def __init__(self, device='/dev/video0', image=None, width=640, log=None):
        self.device, self.image, self.width = device, Path(image).expanduser() if image else None, width
        self.log = log or (lambda msg: None)
        self.n = 0

    def capture(self):
        self.n += 1
        if self.image:
            data = self.image.read_bytes()
        else:
            cmd = ['ffmpeg', '-loglevel', 'error', '-f', 'v4l2', '-i', self.device, '-frames:v', '1',
                   '-vf', f'scale={self.width}:-2', '-f', 'image2', '-c:v', 'mjpeg', '-q:v', '4', '-']
            r = subprocess.run(cmd, capture_output=True, timeout=10)
            data = r.stdout if r.returncode == 0 and r.stdout else None
        self.log(f'look #{self.n} at {time.strftime("%H:%M:%S")}: ' + ('captured' if data else 'camera unavailable'))
        return data

    @staticmethod
    def data_url(jpeg):
        return 'data:image/jpeg;base64,' + base64.b64encode(jpeg).decode()
