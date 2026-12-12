# members/utils/easypay.py

import os
from io import BytesIO
import qrcode
from barcode import Code128
from barcode.writer import ImageWriter
from django.core.files.base import ContentFile
from django.conf import settings

from utils.easypay import (
    calculate_luhn as calculate_luhn_check_digit,
    generate_easypay_number as _shared_generate_easypay_number,
    resolve_easypay_receiver_id,
)

# Default global receiver ID — used when no per-scheme biller code is set.
# Reads EASY_PAY_RECEIVER_ID from settings/.env (falling back to '5047').
DEFAULT_RECEIVER_ID = resolve_easypay_receiver_id()


def generate_easypay_number(policy_id: int, receiver_id: str = None) -> str:
    """
    Delegate to utils.easypay.generate_easypay_number so check digits and
    receiver ID resolution use a single Luhn-verified implementation.
    """
    return _shared_generate_easypay_number(str(policy_id), receiver_id=receiver_id)

def generate_qr_code_image(easypay_number: str) -> ContentFile:
    """
    Generate a QR code for EasyPay that links to the payment URL.
    Returns a Django ContentFile (can be saved to ImageField or FileField).
    """
    from .links import payment_link
    payment_url = payment_link(easypay_number, 0)
    qr = qrcode.make(payment_url)
    buffer = BytesIO()
    qr.save(buffer, format="PNG")
    return ContentFile(buffer.getvalue(), name=f"{easypay_number}_qr.png")


def generate_qr_code_image(easypay_number: str) -> ContentFile:
    """
    Generate a QR code for Easypay that links to the payment URL.
    Returns a Django ContentFile (can be saved to ImageField or FileField).
    """
    # Import here to avoid circular imports
    from .links import payment_link
    
    # Create payment link for the QR code
    payment_url = payment_link(easypay_number, 0)  # Amount will be filled in by the payment system
    
    # Generate QR code
    qr = qrcode.make(payment_url)
    buffer = BytesIO()
    qr.save(buffer, format="PNG")
    return ContentFile(buffer.getvalue(), name=f"{easypay_number}_qr.png")

def generate_barcode_image(easypay_number: str) -> ContentFile:
    """
    Generate a Code128 barcode image for the Easypay number.
    Returns a Django ContentFile.
    """
    buffer = BytesIO()
    barcode = Code128(easypay_number, writer=ImageWriter(options={
        'dpi': 300,
        'module_height': 15.0,
        'quiet_zone': 6.0,
        'font_size': 14,
        'text_distance': 1.0,
    }))
    barcode.write(buffer)
    return ContentFile(buffer.getvalue(), name=f"{easypay_number}_barcode.png")

def save_barcode_to_file(easypay_number: str, output_path: str) -> str:
    """
    Generates a Code128 barcode PNG at 300 DPI and saves it to a file.
    
    Args:
        easypay_number (str): The Easypay number to encode in the barcode
        output_path (str): Full path where the barcode image will be saved
    
    Returns:
        str: Path to the generated barcode image
    """
    # Ensure the directory exists
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    
    # Generate the barcode
    barcode = Code128(easypay_number, writer=ImageWriter(options={
        'dpi': 300,
        'module_height': 15.0,
        'quiet_zone': 6.0,
        'font_size': 14,
        'text_distance': 1.0,
    }))
    
    # Save the barcode to the specified path without the file extension
    # as the barcode library adds it automatically
    path_without_ext = os.path.splitext(output_path)[0]
    saved_path = barcode.save(path_without_ext)
    
    return saved_path

def save_qr_code_to_file(data_url: str, output_path: str) -> str:
    """
    Creates a QR code from a payment link and saves it to a file.
    
    Args:
        data_url (str): The URL or data to encode in the QR code
        output_path (str): Full path where the QR code image will be saved
    
    Returns:
        str: Path to the generated QR code image
    """
    # Ensure the directory exists
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    
    # Create QR code instance
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    
    # Add data to the QR code
    qr.add_data(data_url)
    qr.make(fit=True)
    
    # Create an image from the QR Code instance
    img = qr.make_image(fill_color="black", back_color="white")
    
    # Save the image
    img.save(output_path)
    
    return output_path
