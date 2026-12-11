import {
  browserSupportsWebAuthn,
  platformAuthenticatorIsAvailable,
  startAuthentication,
  startRegistration,
  type AuthenticationResponseJSON,
  type PublicKeyCredentialCreationOptionsJSON,
  type PublicKeyCredentialRequestOptionsJSON,
  type RegistrationResponseJSON,
} from '@simplewebauthn/browser';

export interface BiometricSupportStatus {
  supported: boolean;
  inAppWebView: boolean;
}

export function isInAppWebView(): boolean {
  if (typeof navigator === 'undefined') return false;
  const ua = navigator.userAgent || '';
  return /FBAN|FBAV|Instagram|WhatsApp|Line\/|MicroMessenger|\bwv\b/i.test(ua);
}

export async function checkBiometricSupport(): Promise<BiometricSupportStatus> {
  const inAppWebView = isInAppWebView();
  if (typeof window === 'undefined' || !browserSupportsWebAuthn()) {
    return { supported: false, inAppWebView };
  }
  try {
    const available = await platformAuthenticatorIsAvailable();
    return { supported: Boolean(available), inAppWebView };
  } catch {
    return { supported: false, inAppWebView };
  }
}

export function mapWebAuthnClientError(err: any, mode: 'login' | 'register'): string {
  const name = err?.name || '';
  const msg = String(err?.message || '');

  if (name === 'NotAllowedError') {
    if (mode === 'login') {
      return 'फ़िंगरप्रिंट सत्यापन रद्द किया गया या इस फ़ोन पर कोई अंगूठा जुड़ा नहीं है। कृपया मोबाइल OTP या Google से लॉगिन करें। (Fingerprint cancelled or not enrolled on this device.)';
    }
    return 'फ़िंगरप्रिंट जोड़ने की प्रक्रिया रद्द हुई या समय समाप्त हो गया। कृपया पुनः प्रयास करें। (Fingerprint prompt cancelled or timed out.)';
  }
  if (name === 'InvalidStateError') {
    return 'यह फ़ोन/अंगूठा पहले से इस खाते से जुड़ा हुआ है। (This device is already registered on your account.)';
  }
  if (name === 'SecurityError') {
    return 'सुरक्षा त्रुटि: फ़िंगरप्रिंट लॉगिन के लिए HTTPS (सुरक्षित कनेक्शन) आवश्यक है। (HTTPS secure connection required for WebAuthn.)';
  }
  if (name === 'NotSupportedError') {
    return 'यह ब्राउज़र फ़िंगरप्रिंट लॉगिन सपोर्ट नहीं करता। कृपया Chrome या Safari में खोलें। (Please open in Chrome or Safari.)';
  }
  return msg || 'फ़िंगरप्रिंट प्रक्रिया पूरी नहीं हो सकी। कृपया पुनः प्रयास करें।';
}

export async function runBiometricRegistration(
  optionsJSON: PublicKeyCredentialCreationOptionsJSON
): Promise<RegistrationResponseJSON> {
  return startRegistration({ optionsJSON });
}

export async function runBiometricAuthentication(
  optionsJSON: PublicKeyCredentialRequestOptionsJSON
): Promise<AuthenticationResponseJSON> {
  return startAuthentication({ optionsJSON });
}

export function speakHindiHint(text: string): void {
  if (typeof window === 'undefined' || !('speechSynthesis' in window)) return;
  try {
    window.speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = 'hi-IN';
    utterance.rate = 0.92;
    window.speechSynthesis.speak(utterance);
  } catch {
    // Graceful no-op if TTS engine unavailable
  }
}
