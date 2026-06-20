import os
import sys
from dotenv import load_dotenv

from twilio.rest import Client

from langchain_google_genai import ChatGoogleGenerativeAI

from PyQt5.QtWidgets import (
    QApplication, QWidget, QLabel, QPushButton, QTextEdit,
    QVBoxLayout, QHBoxLayout, QComboBox, QMessageBox
)

# --------------------------------------------------
# Load environment
# --------------------------------------------------
load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_WHATSAPP_NUMBER = os.getenv("TWILIO_WHATSAPP_NUMBER")

if not GEMINI_API_KEY:
    raise ValueError("Missing GEMINI_API_KEY or GOOGLE_API_KEY in .env")

CONTACTS = {
    "Me": "whatsapp:+919985496999",
    "Friend 1": "whatsapp:+918333049938",
    "Friend 2": "whatsapp:+919985496999",
}

llm = ChatGoogleGenerativeAI(
    model="gemini-2.5-flash",
    temperature=0.2,
    google_api_key=GEMINI_API_KEY,
)

def send_whatsapp(to_number: str, text: str) -> str:
    if not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN or not TWILIO_WHATSAPP_NUMBER:
        return "Twilio credentials missing in .env"

    try:
        client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        msg = client.messages.create(
            from_=TWILIO_WHATSAPP_NUMBER,
            to=to_number,
            body=text
        )
        return f"WhatsApp message sent successfully.\nSID: {msg.sid}"
    except Exception as e:
        return f"Failed to send message:\n{str(e)}"

class WhatsAppAgentGUI(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("WhatsApp Agent - PyQt5")
        self.setGeometry(200, 150, 700, 500)

        self.init_ui()

    def init_ui(self):
        main_layout = QVBoxLayout()

        title = QLabel("WhatsApp Messaging Agent")
        title.setStyleSheet("font-size: 20px; font-weight: bold;")

        contact_label = QLabel("Select person:")
        self.contact_box = QComboBox()
        self.contact_box.addItems(CONTACTS.keys())

        style_label = QLabel("Select message style:")
        self.style_box = QComboBox()
        self.style_box.addItems(["Normal", "Friendly", "Professional", "Short"])

        input_label = QLabel("Type your rough message:")
        self.input_text = QTextEdit()
        self.input_text.setPlaceholderText("Example: tell him i will come late today")

        preview_label = QLabel("Polished message preview:")
        self.preview_text = QTextEdit()
        self.preview_text.setReadOnly(True)

        btn_layout = QHBoxLayout()
        self.generate_btn = QPushButton("Generate Message")
        self.send_btn = QPushButton("Send WhatsApp")
        btn_layout.addWidget(self.generate_btn)
        btn_layout.addWidget(self.send_btn)

        self.generate_btn.clicked.connect(self.generate_message)
        self.send_btn.clicked.connect(self.send_message)

        main_layout.addWidget(title)
        main_layout.addWidget(contact_label)
        main_layout.addWidget(self.contact_box)
        main_layout.addWidget(style_label)
        main_layout.addWidget(self.style_box)
        main_layout.addWidget(input_label)
        main_layout.addWidget(self.input_text)
        main_layout.addWidget(preview_label)
        main_layout.addWidget(self.preview_text)
        main_layout.addLayout(btn_layout)

        self.setLayout(main_layout)

    def generate_message(self):
        raw_text = self.input_text.toPlainText().strip()
        selected_person = self.contact_box.currentText()
        style = self.style_box.currentText().lower()

        if not raw_text:
            QMessageBox.warning(self, "Warning", "Please type a message first.")
            return

        prompt = (
            f"Rewrite this WhatsApp message in a {style} style for {selected_person}. "
            f"Keep the meaning same. Output only the final message.\n\n"
            f"{raw_text}"
        )

        try:
            result = llm.invoke(prompt)
            final_text = result.content if hasattr(result, "content") else str(result)
            self.preview_text.setPlainText(final_text)
        except Exception as e:
            QMessageBox.critical(self, "Gemini Error", str(e))

    def send_message(self):
        selected_person = self.contact_box.currentText()
        to_number = CONTACTS[selected_person]
        final_text = self.preview_text.toPlainText().strip()

        if not final_text:
            QMessageBox.warning(self, "Warning", "Generate a message before sending.")
            return

        reply = send_whatsapp(to_number, final_text)

        if reply.startswith("WhatsApp message sent successfully"):
            QMessageBox.information(self, "Success", reply)
        else:
            QMessageBox.critical(self, "Send Error", reply)

if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = WhatsAppAgentGUI()
    window.show()
    sys.exit(app.exec_())