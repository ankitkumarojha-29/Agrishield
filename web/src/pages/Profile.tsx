import { useState, useEffect, useRef } from 'react';
import { 
  Mail, 
  Phone, 
  User, 
  CheckCircle2, 
  MapPin, 
  Languages,
  Sprout,
  Shield,
  AlertTriangle,
  Trash2,
  Key,
  Info,
  X,
  Fingerprint,
  Smartphone
} from 'lucide-react';
import { api, type Farm } from '../api';
import { useUserRole, DEFAULT_AVATAR } from '../context/RoleContext';
import { initGoogleSignIn } from '../utils/googleAuth';
import {
  checkBiometricSupport,
  mapWebAuthnClientError,
  runBiometricRegistration,
} from '../utils/webauthn';

const AVATAR_PRESETS = [
  { label: 'किसान', url: 'https://images.unsplash.com/photo-1507003211169-0a1dd7228f2d?auto=format&fit=crop&w=128&q=80&fm=webp' },
  { label: 'महिला किसान', url: 'https://images.unsplash.com/photo-1544005313-94ddf0286df2?auto=format&fit=crop&w=128&q=80&fm=webp' },
  { label: 'अधिकारी', url: 'https://images.unsplash.com/photo-1500648767791-00dcc994a43e?auto=format&fit=crop&w=128&q=80&fm=webp' },
  { label: 'प्रशासक', url: 'https://images.unsplash.com/photo-1472099645785-5658abf4ff4e?auto=format&fit=crop&w=128&q=80&fm=webp' },
];

export default function Profile() {
  const { role, avatarUrl, setAvatarUrl } = useUserRole();
  const [userData, setUserData] = useState<any>(null);
  const [farms, setFarms] = useState<Farm[]>([]);
  const [loading, setLoading] = useState(true);
  const [photoSaving, setPhotoSaving] = useState(false);
  const [saveMessage, setSaveMessage] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Google Account Linking state
  const [googleLinking, setGoogleLinking] = useState(false);
  const [googleLinkError, setGoogleLinkError] = useState<string | null>(null);
  const [googleUnlinkLoading, setGoogleUnlinkLoading] = useState(false);
  const [isGoogleLinkRendered, setIsGoogleLinkRendered] = useState(false);
  const googleLinkBtnRef = useRef<HTMLDivElement>(null);

  // WebAuthn Fingerprint Device Management state
  const [biometricSupported, setBiometricSupported] = useState(false);
  const [biometricDevices, setBiometricDevices] = useState<Array<{
    id: string;
    device_label: string;
    is_active: boolean;
    created_at: string | null;
    last_used_at: string | null;
    revoked_at: string | null;
  }>>([]);
  const [biometricLoading, setBiometricLoading] = useState(false);
  const [biometricError, setBiometricError] = useState<string | null>(null);
  const [biometricRequiresRelogin, setBiometricRequiresRelogin] = useState(false);

  // Farmer Account Deletion modal & OTP state
  const [showDeleteModal, setShowDeleteModal] = useState(false);
  const [deleteReason, setDeleteReason] = useState('');
  const [deleteOtp, setDeleteOtp] = useState('');
  const [deleteOtpSent, setDeleteOtpSent] = useState(false);
  const [deleteLoading, setDeleteLoading] = useState(false);
  const [deleteDevOtp, setDeleteDevOtp] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [deleteSuccessMsg, setDeleteSuccessMsg] = useState<string | null>(null);

  const handleRequestDeleteOtp = async () => {
    setDeleteLoading(true);
    setDeleteError(null);
    try {
      const res = await api.requestAccountDeletionOtp();
      if (res.success && res.data) {
        setDeleteOtpSent(true);
        if (res.data.otp_code) {
          setDeleteDevOtp(res.data.otp_code);
          setDeleteOtp(res.data.otp_code);
        }
      } else {
        setDeleteError(res?.error?.message || 'OTP नहीं भेजा जा सका, दोबारा प्रयास करें');
      }
    } catch (err: any) {
      setDeleteError(err.response?.data?.error?.message || err.message || 'OTP भेजने में समस्या आई');
    } finally {
      setDeleteLoading(false);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteOtp || deleteOtp.trim().length !== 6) {
      setDeleteError('कृपया 6 अंकों का सही OTP कोड डालें');
      return;
    }
    setDeleteLoading(true);
    setDeleteError(null);
    try {
      const res = await api.confirmAccountDeletion(deleteOtp.trim(), deleteReason.trim());
      if (res.success && res.data) {
        setDeleteSuccessMsg(res.data.message || 'खाता 180 दिनों की वैधानिक अवधि के लिए बंद कर दिया गया है।');
        setTimeout(() => {
          localStorage.removeItem('access_token');
          localStorage.removeItem('user_role');
          localStorage.removeItem('farmer_session_expires_at');
          localStorage.removeItem('farmer_phone');
          localStorage.removeItem('farmer_name');
          window.location.href = '/login?deleted=true';
        }, 3500);
      } else {
        setDeleteError(res?.error?.message || 'खाता बंद नहीं हो सका');
      }
    } catch (err: any) {
      setDeleteError(err.response?.data?.error?.message || err.message || 'खाता बंद करने में समस्या आई');
    } finally {
      setDeleteLoading(false);
    }
  };

  useEffect(() => {
    loadUserProfile();
    checkBiometricSupport().then((st) => setBiometricSupported(st.supported));
    loadBiometricDevices();
  }, []);

  const loadBiometricDevices = async () => {
    try {
      const res = await api.webauthnListCredentials();
      if (res?.success && res.data?.credentials) {
        setBiometricDevices(res.data.credentials);
      }
    } catch {
      // Ignore if session offline
    }
  };

  const handleAddThisDeviceFingerprint = async () => {
    setBiometricLoading(true);
    setBiometricError(null);
    setBiometricRequiresRelogin(false);
    try {
      const optRes = await api.webauthnRegisterOptions();
      if (!optRes?.success || !optRes.data?.options) {
        setBiometricError(optRes?.error?.message || 'फ़िंगरप्रिंट सेटअप शुरू नहीं हो सका।');
        return;
      }
      const attestation = await runBiometricRegistration(optRes.data.options);
      const verifyRes = await api.webauthnRegisterVerify({
        challenge_id: optRes.data.challenge_id,
        credential: attestation,
      });
      if (verifyRes?.success) {
        if (userData?.id) localStorage.setItem(`agy_bio_prompted_${userData.id}`, '1');
        setSaveMessage(verifyRes.data?.message || 'फ़िंगरप्रिंट डिवाइस सफलतापूर्वक जुड़ गया है!');
        setTimeout(() => setSaveMessage(null), 4500);
        await loadBiometricDevices();
      } else {
        setBiometricError(verifyRes?.error?.message || 'फ़िंगरप्रिंट पंजीकरण विफल रहा।');
      }
    } catch (err: any) {
      const code = err?.response?.data?.error?.code;
      if (code === 'STEPUP_REQUIRED') setBiometricRequiresRelogin(true);
      setBiometricError(err?.response?.data?.error?.message || mapWebAuthnClientError(err, 'register'));
    } finally {
      setBiometricLoading(false);
    }
  };

  const handleRevokeFingerprintDevice = async (credId: string, label: string) => {
    if (!window.confirm(`क्या आप वाकई डिवाइस "${label}" का फ़िंगरप्रिंट लॉगिन हटाना चाहते हैं?`)) return;
    setBiometricLoading(true);
    setBiometricError(null);
    setBiometricRequiresRelogin(false);
    try {
      const res = await api.webauthnRevokeCredential(credId);
      if (res?.success) {
        setSaveMessage(res.data?.message || 'डिवाइस हटा दिया गया है।');
        setTimeout(() => setSaveMessage(null), 4000);
        await loadBiometricDevices();
      } else {
        setBiometricError(res?.error?.message || 'डिवाइस हटाया नहीं जा सका।');
      }
    } catch (err: any) {
      const code = err?.response?.data?.error?.code;
      if (code === 'STEPUP_REQUIRED') setBiometricRequiresRelogin(true);
      setBiometricError(err?.response?.data?.error?.message || 'डिवाइस हटाने में समस्या आई।');
    } finally {
      setBiometricLoading(false);
    }
  };

  // Initialize GIS button for account linking if not linked
  useEffect(() => {
    if (!userData?.google_id && googleLinkBtnRef.current) {
      const rendered = initGoogleSignIn(
        googleLinkBtnRef.current,
        async (resp) => {
          setGoogleLinking(true);
          setGoogleLinkError(null);
          try {
            const res = await api.linkGoogleAccount(resp.credential);
            if (res && res.success && res.data?.user) {
              setUserData((prev: any) => ({ ...prev, ...res.data.user, google_id: res.data.user.google_id }));
              setSaveMessage('Google खाता सफलतापूर्वक जुड़ गया है! (Google account linked)');
              setTimeout(() => setSaveMessage(null), 4000);
            } else {
              setGoogleLinkError(res?.error?.message || 'Failed to link Google account.');
            }
          } catch (err: any) {
            setGoogleLinkError(err.response?.data?.error?.message || err.message || 'Google linking failed.');
          } finally {
            setGoogleLinking(false);
          }
        },
        (err) => {
          console.info("GIS linking notice:", err.message);
          setIsGoogleLinkRendered(false);
        },
        'signin_with'
      );
      setIsGoogleLinkRendered(!!rendered);
    }
  }, [userData?.google_id]);

  const handleUnlinkGoogle = async () => {
    if (!window.confirm("क्या आप वाकई अपना Google खाता हटाना चाहते हैं? आप अपने पंजीकृत मोबाइल नंबर से लॉगिन करते रहेंगे।")) {
      return;
    }
    setGoogleUnlinkLoading(true);
    setGoogleLinkError(null);
    try {
      const res = await api.unlinkGoogleAccount();
      if (res && res.success) {
        setUserData((prev: any) => ({ ...prev, google_id: null }));
        setSaveMessage('Google खाता हटा दिया गया है (Google unlinked)');
        setTimeout(() => setSaveMessage(null), 4000);
      } else {
        setGoogleLinkError(res?.error?.message || 'Failed to unlink Google account.');
      }
    } catch (err: any) {
      setGoogleLinkError(err.response?.data?.error?.message || err.message || 'Unlink failed.');
    } finally {
      setGoogleUnlinkLoading(false);
    }
  };

  const loadUserProfile = async () => {
    setLoading(true);
    try {
      const [meRes, farmRes] = await Promise.allSettled([
        api.getMe(),
        api.getFarms()
      ]);

      if (meRes.status === 'fulfilled' && meRes.value.success) {
        setUserData(meRes.value.data);
        if (meRes.value.data.avatar_url) {
          setAvatarUrl(meRes.value.data.avatar_url);
        }
      }
      if (farmRes.status === 'fulfilled' && farmRes.value.success) {
        setFarms(farmRes.value.data);
      }
    } catch (e) {
      console.error("Error loading user profile", e);
    } finally {
      setLoading(false);
    }
  };

  const handleImageChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file) {
      setPhotoSaving(true);
      const reader = new FileReader();
      reader.onloadend = () => {
        const base64String = reader.result as string;
        const img = new Image();
        img.onload = async () => {
          const canvas = document.createElement('canvas');
          const maxDim = 320;
          let w = img.width;
          let h = img.height;
          if (w > maxDim || h > maxDim) {
            if (w > h) {
              h = Math.round((h * maxDim) / w);
              w = maxDim;
            } else {
              w = Math.round((w * maxDim) / h);
              h = maxDim;
            }
          }
          canvas.width = w;
          canvas.height = h;
          const ctx = canvas.getContext('2d');
          const finalUri = ctx ? (ctx.drawImage(img, 0, 0, w, h), canvas.toDataURL('image/webp', 0.85)) : base64String;
          
          setAvatarUrl(finalUri);
          try {
            await api.updateProfile({ avatar_url: finalUri });
            setSaveMessage('प्रोफ़ाइल फोटो डेटाबेस में सुरक्षित हो गई (Photo saved to database)');
            setTimeout(() => setSaveMessage(null), 4500);
          } catch (err) {
            console.error("Failed to save avatar to server", err);
          } finally {
            setPhotoSaving(false);
          }
        };
        img.src = base64String;
      };
      reader.readAsDataURL(file);
    }
  };

  const selectPresetAvatar = async (presetUrl: string) => {
    setPhotoSaving(true);
    setAvatarUrl(presetUrl);
    try {
      await api.updateProfile({ avatar_url: presetUrl });
      setSaveMessage('प्रोफ़ाइल अवतार अपडेट हो गया (Avatar updated)');
      setTimeout(() => setSaveMessage(null), 4000);
    } catch (err) {
      console.error("Failed to save avatar", err);
    } finally {
      setPhotoSaving(false);
    }
  };

  const displayName = userData?.name || localStorage.getItem('farmer_name') || (role === 'admin' ? 'System Administrator' : 'किसान भाई (Farmer)');
  const displayPhone = userData?.phone || localStorage.getItem('farmer_phone') || 'N/A';
  const displayEmail = userData?.email || (role === 'admin' ? 'admin@agrishield.com' : 'N/A');
  const totalAreaHa = farms.reduce((acc, f) => acc + ((f.area_m2 || 0) / 10000), 0);
  const totalAreaAcre = farms.reduce((acc, f) => acc + ((f.area_m2 || 0) / 4046.86), 0);

  if (loading) {
    return (
      <div className="flex flex-col items-center justify-center min-h-[400px] text-slate-500 gap-3">
        <div className="animate-spin rounded-full h-8 w-8 border-3 border-emerald-600 border-t-transparent"></div>
        <p className="text-xs font-semibold">प्रोफ़ाइल लोड हो रही है (Loading Profile)...</p>
      </div>
    );
  }

  return (
    <div className="p-4 md:p-8 max-w-[1000px] mx-auto w-full flex flex-col gap-6 animate-in fade-in duration-300">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <span className={`text-xs font-bold uppercase tracking-wider px-2.5 py-0.5 rounded-full border ${
            role === 'admin' 
              ? 'text-sky-800 bg-sky-50 border-sky-200' 
              : 'text-emerald-800 bg-emerald-50 border-emerald-200'
          }`}>
            {role === 'admin' ? 'प्रशासक खाता (Admin Console)' : 'किसान पहचान (PMFBY Farmer ID)'}
          </span>
          <h1 className="text-2xl md:text-3xl font-black text-slate-900 mt-1">
            {role === 'admin' ? 'Administrator Profile' : 'मेरी किसान प्रोफ़ाइल (My Profile)'}
          </h1>
        </div>

        <div className="flex items-center gap-2">
          <span className="flex items-center gap-1.5 text-xs font-bold text-emerald-800 bg-emerald-50 border border-emerald-200 px-3 py-1.5 rounded-xl shadow-2xs">
            <CheckCircle2 size={15} className="text-emerald-600" />
            आधार व फोन सत्यापित (Verified)
          </span>
        </div>
      </div>

      <div className="grid md:grid-cols-3 gap-6">
        {/* Left Column: Profile Card */}
        <div className="md:col-span-1 flex flex-col gap-5">
          <div className="bg-white border border-slate-200 rounded-3xl p-6 flex flex-col items-center text-center shadow-xs">
            <div 
              className="w-28 h-28 rounded-full overflow-hidden border-4 border-emerald-100 mb-2 shadow-sm relative group cursor-pointer"
              onClick={() => !photoSaving && fileInputRef.current?.click()}
            >
              <img 
                alt="Profile Avatar" 
                className="w-full h-full object-cover" 
                src={avatarUrl || DEFAULT_AVATAR}
                width={112}
                height={112}
                decoding="async"
                onError={(e) => { e.currentTarget.src = DEFAULT_AVATAR; }}
              />
              <div className="absolute inset-0 bg-black/40 flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity">
                <span className="text-white text-[11px] font-bold">
                  {photoSaving ? 'सहेजा जा रहा है...' : 'फोटो बदलें'}
                </span>
              </div>
              {photoSaving && (
                <div className="absolute inset-0 bg-black/50 flex items-center justify-center">
                  <div className="w-5 h-5 border-2 border-white border-t-transparent rounded-full animate-spin"></div>
                </div>
              )}
            </div>

            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              disabled={photoSaving}
              className="text-[11px] font-bold text-emerald-700 hover:text-emerald-900 mb-2 underline underline-offset-2"
            >
              {photoSaving ? 'क्लाउड में सहेजा जा रहा है...' : 'नई फोटो अपलोड करें'}
            </button>

            {/* Quick Preset Avatars */}
            <div className="w-full mt-1 mb-3 pt-2.5 border-t border-slate-100">
              <p className="text-[10px] font-bold uppercase tracking-wider text-slate-400 mb-1.5">
                अवतार चुनें (Choose Avatar)
              </p>
              <div className="flex items-center justify-center gap-2">
                {AVATAR_PRESETS.map((p, idx) => (
                  <button
                    key={idx}
                    type="button"
                    title={p.label}
                    onClick={() => selectPresetAvatar(p.url)}
                    disabled={photoSaving}
                    className={`w-9 h-9 rounded-full overflow-hidden border-2 transition-all p-0.5 ${
                      avatarUrl === p.url ? 'border-emerald-600 scale-110 shadow-xs ring-2 ring-emerald-400/30' : 'border-slate-200 hover:border-emerald-400 opacity-75 hover:opacity-100'
                    }`}
                  >
                    <img 
                      src={p.url} 
                      alt={p.label} 
                      className="w-full h-full rounded-full object-cover" 
                      width={36}
                      height={36}
                      loading="lazy"
                      decoding="async"
                      onError={(e) => { e.currentTarget.src = DEFAULT_AVATAR; }}
                    />
                  </button>
                ))}
              </div>
            </div>

            {saveMessage && (
              <div className="w-full p-2 mb-3 bg-emerald-50 border border-emerald-200 rounded-xl text-[11px] font-semibold text-emerald-900 text-center animate-in fade-in">
                ✓ {saveMessage}
              </div>
            )}

            <input 
              type="file" 
              accept="image/*" 
              className="hidden" 
              ref={fileInputRef} 
              onChange={handleImageChange}
            />

            <h3 className="text-lg font-extrabold text-slate-900">{displayName}</h3>
            {role === 'farmer' ? (
              <p className="text-emerald-800 font-mono font-bold text-sm my-1 flex items-center justify-center gap-1">
                <Phone size={14} /> {displayPhone}
              </p>
            ) : (
              <p className="text-slate-500 text-xs my-1 flex items-center justify-center gap-1">
                <Mail size={14} /> {displayEmail}
              </p>
            )}

            <div className="w-full mt-3 pt-3 border-t border-slate-100 text-xs text-slate-500 space-y-2 text-left">
              <div className="flex items-center justify-between">
                <span>भूमिका (Role):</span>
                <strong className="text-slate-800 uppercase">{role}</strong>
              </div>
              <div className="flex items-center justify-between">
                <span>खाता शुरू होने की तारीख:</span>
                <strong className="text-slate-800">
                  {userData?.created_at ? userData.created_at.split('T')[0] : 'सक्रिय (Active)'}
                </strong>
              </div>
              {role === 'farmer' && (
                <div className="flex items-center justify-between">
                  <span>मेरे कुल खेत (Plots):</span>
                  <strong className="text-emerald-700 font-bold">{farms.length} खेत</strong>
                </div>
              )}
            </div>
          </div>

          {/* Quick Statistics Strip */}
          {role === 'farmer' && (
            <div className="bg-emerald-50/70 border border-emerald-200/80 rounded-2xl p-4 text-xs space-y-2">
              <div className="flex items-center gap-2 text-emerald-900 font-bold">
                <Sprout size={16} className="text-emerald-700" />
                <span>खेत का कुल नाप (Total Land):</span>
              </div>
              <p className="text-2xl font-black text-emerald-950">
                {totalAreaAcre.toFixed(2)} एकड़ <span className="text-xs font-normal text-emerald-800">({totalAreaHa.toFixed(2)} Ha)</span>
              </p>
              <p className="text-[11px] text-emerald-800/80">
                सैटेलाइट और GPS द्वारा जांची गई सीमाएं
              </p>
            </div>
          )}
        </div>

        {/* Right Column: Farmer / Admin Details */}
        <div className="md:col-span-2 space-y-6">
          {/* Identity & Contact Details */}
          <div className="bg-white border border-slate-200 rounded-3xl p-6 shadow-xs space-y-4">
            <h3 className="text-sm font-bold text-slate-900 uppercase tracking-wider border-b border-slate-100 pb-3 flex items-center gap-2">
              <User size={16} className="text-emerald-600" />
              <span>व्यक्तिगत विवरण (Personal Details)</span>
            </h3>

            <div className="grid sm:grid-cols-2 gap-4 text-xs">
              <div className="p-3.5 bg-slate-50 rounded-xl border border-slate-100">
                <span className="text-slate-400 font-bold uppercase text-[10px] block">किसान का नाम</span>
                <p className="text-sm font-bold text-slate-900 mt-1">{displayName}</p>
              </div>

              <div className="p-3.5 bg-slate-50 rounded-xl border border-slate-100">
                <span className="text-slate-400 font-bold uppercase text-[10px] block">मोबाइल नंबर</span>
                <p className="text-sm font-bold text-slate-900 mt-1">{displayPhone}</p>
              </div>

              <div className="p-3.5 bg-slate-50 rounded-xl border border-slate-100">
                <span className="text-slate-400 font-bold uppercase text-[10px] block">ईमेल (Email ID)</span>
                <p className="text-sm font-bold text-slate-900 mt-1">{displayEmail}</p>
              </div>

              <div className="p-3.5 bg-slate-50 rounded-xl border border-slate-100">
                <span className="text-slate-400 font-bold uppercase text-[10px] block">पसंदीदा भाषा (Language)</span>
                <p className="text-sm font-bold text-slate-900 mt-1 flex items-center gap-1">
                  <Languages size={14} className="text-emerald-600" /> हिंदी / English
                </p>
              </div>
            </div>
          </div>

          {/* Identity & Account Linking Card */}
          <div className="bg-white border border-slate-200 rounded-3xl p-6 shadow-xs space-y-4">
            <h3 className="text-sm font-bold text-slate-900 uppercase tracking-wider border-b border-slate-100 pb-3 flex items-center justify-between">
              <div className="flex items-center gap-2">
                <Shield size={16} className="text-emerald-600" />
                <span>खाता सुरक्षा व लॉगिन लिंक्स (Login Methods)</span>
              </div>
              <span className="text-[10px] bg-slate-100 text-slate-600 px-2 py-0.5 rounded-full font-mono">
                ID: {userData?.id ? `${userData.id.slice(0, 8)}...` : 'N/A'}
              </span>
            </h3>

            {googleLinkError && (
              <div className="p-3 bg-red-50 border border-red-200 rounded-xl text-xs text-red-700 flex items-center gap-2">
                <AlertTriangle size={15} className="shrink-0" />
                <span>{googleLinkError}</span>
              </div>
            )}

            <div className="space-y-3">
              {/* Mobile Phone Verification Status */}
              <div className="p-3.5 bg-slate-50 rounded-2xl border border-slate-200/80 flex items-center justify-between text-xs">
                <div className="flex items-center gap-3">
                  <div className="w-8 h-8 rounded-xl bg-emerald-100 text-emerald-800 flex items-center justify-center font-bold">
                    <Phone size={15} />
                  </div>
                  <div>
                    <span className="font-bold text-slate-900 block">सत्यापित मोबाइल नंबर (Primary Phone)</span>
                    <span className="text-slate-500 font-mono text-[11px]">{displayPhone}</span>
                  </div>
                </div>
                <span className="text-[11px] font-bold text-emerald-700 bg-emerald-50 px-2.5 py-1 rounded-full border border-emerald-200 flex items-center gap-1">
                  <CheckCircle2 size={12} />
                  <span>सत्यापित (Verified)</span>
                </span>
              </div>

              {/* Google Account Linking Status */}
              <div className="p-3.5 bg-slate-50 rounded-2xl border border-slate-200/80 flex flex-col sm:flex-row sm:items-center justify-between gap-3 text-xs">
                <div className="flex items-center gap-3">
                  <div className="w-8 h-8 rounded-xl bg-white border border-slate-200 shadow-xs flex items-center justify-center">
                    <svg className="w-4 h-4 shrink-0" viewBox="0 0 24 24">
                      <path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z" />
                      <path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z" />
                      <path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.06H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.94l2.85-2.22.81-.63z" />
                      <path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.06l3.66 2.84c.87-2.6 3.3-4.52 6.16-4.52z" />
                    </svg>
                  </div>
                  <div>
                    <span className="font-bold text-slate-900 block">Google खाता (Google Account)</span>
                    <span className="text-slate-500 text-[11px]">
                      {userData?.google_id ? (userData.email || 'Google खाता जुड़ा हुआ है') : 'कोई Google खाता जुड़ा नहीं है'}
                    </span>
                  </div>
                </div>

                {userData?.google_id ? (
                  <div className="flex items-center gap-2">
                    <span className="text-[11px] font-bold text-emerald-700 bg-emerald-50 px-2.5 py-1 rounded-full border border-emerald-200 flex items-center gap-1">
                      <CheckCircle2 size={12} />
                      <span>जुड़ा हुआ (Linked)</span>
                    </span>
                    <button
                      type="button"
                      onClick={handleUnlinkGoogle}
                      disabled={googleUnlinkLoading}
                      className="text-[11px] text-red-600 hover:text-red-800 hover:underline px-2 py-1 font-semibold"
                    >
                      {googleUnlinkLoading ? 'हटा रहे हैं...' : 'हटाएं (Unlink)'}
                    </button>
                  </div>
                ) : (
                  <div className="flex items-center gap-2">
                    <div ref={googleLinkBtnRef} className={isGoogleLinkRendered ? 'block' : 'hidden'} />
                    {!isGoogleLinkRendered && (
                      <button
                        type="button"
                        onClick={() => {
                          const btn = googleLinkBtnRef.current?.querySelector('div[role="button"]') as HTMLElement;
                          if (btn) btn.click();
                          else alert("Google Client ID सेट करने के बाद 1-क्लिक में Google खाता जोड़ सकते हैं।");
                        }}
                        disabled={googleLinking}
                        className="px-3 py-1.5 bg-slate-900 hover:bg-slate-800 text-white rounded-xl text-xs font-bold transition-all shadow-xs"
                      >
                        {googleLinking ? 'जोड़ रहे हैं...' : '🔗 Link Google Account'}
                      </button>
                    )}
                  </div>
                )}
              </div>

              {/* Fingerprint / Biometric Passkey Security */}
              <div className="p-4 bg-emerald-50/50 rounded-2xl border border-emerald-200/80 space-y-3 text-xs">
                <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2.5">
                  <div className="flex items-center gap-3">
                    <div className="w-8 h-8 rounded-xl bg-emerald-600 text-white flex items-center justify-center shrink-0">
                      <Fingerprint size={17} />
                    </div>
                    <div>
                      <span className="font-bold text-slate-900 block">
                        फ़िंगरप्रिंट लॉगिन व डिवाइस सुरक्षा (Fingerprint Passkeys)
                      </span>
                      <span className="text-slate-600 text-[11px]">
                        {role === 'admin'
                          ? 'Enable 1-tap hardware-backed biometric sign-in for this Admin Console.'
                          : 'बिना मोबाइल नंबर या OTP डाले 1-टैप में लॉगिन करें। आपका फ़िंगरप्रिंट केवल आपके फ़ोन में सुरक्षित रहता है।'}
                      </span>
                    </div>
                  </div>
                  {biometricSupported ? (
                    <button
                      type="button"
                      disabled={biometricLoading}
                      onClick={handleAddThisDeviceFingerprint}
                      className="px-3.5 py-2 bg-emerald-600 hover:bg-emerald-700 text-white rounded-xl text-xs font-bold transition-all shadow-xs flex items-center justify-center gap-1.5 shrink-0 disabled:opacity-50 cursor-pointer"
                    >
                      <Fingerprint size={14} />
                      <span>{biometricLoading ? 'प्रक्रिया जारी...' : 'इस डिवाइस का अंगूठा जोड़ें'}</span>
                    </button>
                  ) : (
                    <span className="text-[11px] font-semibold text-slate-500 bg-white px-2.5 py-1 rounded-lg border border-slate-200 shrink-0">
                      Browser sensor unavailable
                    </span>
                  )}
                </div>

                {biometricError && (
                  <div className="p-2.5 bg-red-50 border border-red-200 rounded-xl text-xs text-red-700 space-y-1.5">
                    <div className="flex items-start gap-2">
                      <AlertTriangle size={14} className="shrink-0 mt-0.5" />
                      <span>{biometricError}</span>
                    </div>
                    {biometricRequiresRelogin && (
                      <button
                        type="button"
                        onClick={() => {
                          localStorage.removeItem('access_token');
                          window.location.href = '/login';
                        }}
                        className="text-[11px] font-bold text-red-800 underline cursor-pointer"
                      >
                        दोबारा लॉगिन करें (Re-Login Now) &rarr;
                      </button>
                    )}
                  </div>
                )}

                {biometricDevices.length > 0 && (
                  <div className="space-y-2 pt-2 border-t border-emerald-200/70">
                    <p className="text-[10px] font-bold uppercase tracking-wider text-slate-500">
                      पंजीकृत डिवाइस ({biometricDevices.filter((d) => d.is_active).length} सक्रिय)
                    </p>
                    {biometricDevices.map((dev) => (
                      <div
                        key={dev.id}
                        className={`p-2.5 rounded-xl border flex items-center justify-between gap-2 ${
                          dev.is_active ? 'bg-white border-slate-200' : 'bg-slate-100/70 border-slate-200 opacity-70'
                        }`}
                      >
                        <div className="flex items-center gap-2.5 min-w-0">
                          <Smartphone size={15} className={dev.is_active ? 'text-emerald-600 shrink-0' : 'text-slate-400 shrink-0'} />
                          <div className="min-w-0">
                            <span className="font-bold text-slate-900 block truncate">{dev.device_label}</span>
                            <span className="text-[10px] text-slate-500 block">
                              {dev.is_active
                                ? `जुड़ा: ${dev.created_at ? dev.created_at.split('T')[0] : 'Active'}${dev.last_used_at ? ` • अंतिम उपयोग: ${dev.last_used_at.split('T')[0]}` : ''}`
                                : `हटाया गया (Revoked: ${dev.revoked_at ? dev.revoked_at.split('T')[0] : ''})`}
                            </span>
                          </div>
                        </div>
                        {dev.is_active ? (
                          <button
                            type="button"
                            disabled={biometricLoading}
                            onClick={() => handleRevokeFingerprintDevice(dev.id, dev.device_label)}
                            className="text-[11px] font-bold text-rose-700 hover:text-rose-900 bg-rose-50 hover:bg-rose-100 border border-rose-200 px-2.5 py-1 rounded-lg transition-colors shrink-0 cursor-pointer"
                          >
                            हटाएं (Revoke)
                          </button>
                        ) : (
                          <span className="text-[10px] font-bold text-slate-500 px-2 py-0.5 rounded-full bg-slate-200">
                            निष्क्रिय
                          </span>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          </div>

          {/* Registered Land Parcels List */}
          {role === 'farmer' && (
            <div className="bg-white border border-slate-200 rounded-3xl p-6 shadow-xs space-y-4">
              <div className="flex items-center justify-between border-b border-slate-100 pb-3">
                <h3 className="text-sm font-bold text-slate-900 uppercase tracking-wider flex items-center gap-2">
                  <MapPin size={16} className="text-emerald-600" />
                  <span>मेरे खेत ({farms.length})</span>
                </h3>
              </div>

              {farms.length === 0 ? (
                <p className="text-xs text-slate-400 py-4 text-center">
                  अभी कोई खेत नहीं जुड़ा है। 'नया खेत जोड़ें' पर जाकर अपना खेत दर्ज करें।
                </p>
              ) : (
                <div className="space-y-3">
                  {farms.map((farm) => (
                    <div key={farm.id} className="p-3.5 rounded-2xl border border-slate-200 bg-slate-50/50 flex items-center justify-between text-xs">
                      <div>
                        <span className="font-bold text-slate-900 text-sm block">{farm.name}</span>
                        <span className="text-slate-500 text-[11px]">
                          फसल: <strong>{farm.crop || 'खुला खेत'}</strong> • नाप: <strong>{farm.area_m2 ? (farm.area_m2 / 4046.86).toFixed(2) : '0.00'} एकड़</strong> ({farm.area_m2 ? (farm.area_m2 / 10000).toFixed(2) : '0.00'} Ha)
                        </span>
                      </div>
                      <span className="text-[10px] font-bold px-2.5 py-1 rounded-full bg-emerald-100 text-emerald-800 border border-emerald-200">
                        GPS सत्यापित
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* Account Deletion & Statutory Quarantine Section (Farmer Only) */}
          {role === 'farmer' && (
            <div className="bg-rose-50/40 border border-rose-200/80 rounded-3xl p-5 md:p-6 shadow-xs space-y-4">
              <div className="flex items-start md:items-center justify-between gap-3 border-b border-rose-100 pb-3">
                <div className="flex items-center gap-2 text-rose-800">
                  <Trash2 size={18} className="text-rose-600 shrink-0" />
                  <h3 className="text-sm font-bold uppercase tracking-wider">
                    खाता बंद करना (Account Deletion & DPDP Act 2023)
                  </h3>
                </div>
                <span className="text-[10px] font-bold px-2 py-0.5 rounded-full bg-rose-100 text-rose-700 shrink-0 border border-rose-200">
                  DPDP Act 2023
                </span>
              </div>

              <div className="text-xs text-slate-600 space-y-2 leading-relaxed">
                <p>
                  यदि आप AgriShield पर अपना खाता बंद करना चाहते हैं, तो भारतीय डिजिटल व्यक्तिगत डेटा संरक्षण कानून (DPDP Act, 2023 धारा 8(7)) के अनुसार:
                </p>
                <ul className="list-disc list-inside space-y-1 text-[11px] text-slate-600 pl-1">
                  <li>आपका लॉगिन तुरंत बंद कर दिया जाएगा।</li>
                  <li><strong>180-दिवसीय वैधानिक अवधि:</strong> अगले 180 दिनों तक आपका खाता सुरक्षित रहेगा; आप चाहें तो इसे कभी भी फिर से चालू (Restore) करा सकते हैं।</li>
                  <li>180 दिन पूरे होने पर आपकी व्यक्तिगत पहचान (फोन, नाम) हमेशा के लिए मिटा दी जाएगी।</li>
                </ul>
              </div>

              <div className="pt-2 flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-3">
                <div className="text-[11px] text-slate-500 flex items-center gap-1.5">
                  <Info size={14} className="text-slate-400 shrink-0" />
                  <span>शिकायत निवारण: grievance@agrishield.in</span>
                </div>
                <button
                  type="button"
                  onClick={() => {
                    setShowDeleteModal(true);
                    setDeleteError(null);
                    setDeleteSuccessMsg(null);
                  }}
                  className="px-4 py-2 bg-white hover:bg-rose-600 text-rose-700 hover:text-white border border-rose-300 hover:border-rose-600 rounded-xl text-xs font-bold transition-all shadow-xs flex items-center justify-center gap-2 cursor-pointer"
                >
                  <Trash2 size={14} />
                  <span>खाता बंद करने की अर्जी दें (Delete Account)</span>
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Account Deletion Confirmation & Statutory OTP Modal */}
      {showDeleteModal && (
        <div className="fixed inset-0 z-50 bg-slate-900/60 backdrop-blur-xs flex items-center justify-center p-4 overflow-y-auto animate-in fade-in duration-150">
          <div className="bg-white rounded-3xl max-w-lg w-full p-6 shadow-2xl border border-slate-200 space-y-5 my-8">
            <div className="flex items-start justify-between gap-3 border-b border-slate-100 pb-3">
              <div className="flex items-center gap-2.5 text-rose-700">
                <div className="p-2 rounded-xl bg-rose-100 text-rose-700">
                  <AlertTriangle size={20} />
                </div>
                <div>
                  <h3 className="text-base font-bold text-slate-900">
                    खाता बंद करना (180-दिवसीय वैधानिक अवधि)
                  </h3>
                  <p className="text-[11px] text-slate-500">
                    Statutory Account Deletion under DPDP Act 2023 Sec 8(7)
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => {
                  if (!deleteLoading) setShowDeleteModal(false);
                }}
                className="p-1 text-slate-400 hover:text-slate-700 rounded-lg transition-colors cursor-pointer"
              >
                <X size={18} />
              </button>
            </div>

            {deleteSuccessMsg ? (
              <div className="p-4 rounded-2xl bg-emerald-50 border border-emerald-200 text-center space-y-2">
                <CheckCircle2 size={32} className="text-emerald-600 mx-auto" />
                <h4 className="text-sm font-bold text-emerald-900">खाता 180 दिनों की वैधानिक अवधि के लिए बंद हुआ</h4>
                <p className="text-xs text-emerald-800 leading-relaxed">{deleteSuccessMsg}</p>
                <p className="text-[11px] text-emerald-600 pt-2 font-medium">आपको लॉगिन पेज पर भेजा जा रहा है...</p>
              </div>
            ) : (
              <div className="space-y-4">
                <div className="bg-amber-50 border border-amber-200 rounded-2xl p-3.5 text-xs text-amber-900 space-y-1.5 leading-relaxed">
                  <p className="font-bold flex items-center gap-1.5 text-amber-950">
                    <Info size={14} className="text-amber-700 shrink-0" />
                    <span>वैधानिक सुरक्षा सूचना (DPDP Act 2023 Notice):</span>
                  </p>
                  <ul className="list-disc list-inside space-y-1 text-[11px] text-amber-800">
                    <li>आपका लॉगिन और ऐप इस्तेमाल तुरंत बंद हो जाएगा।</li>
                    <li>सरकारी नियमानुसार 180 दिनों की वैधानिक अवधि में खाता सुरक्षित रहेगा ताकि आप चाहें तो इसे पुनः चालू (Restore) करा सकें।</li>
                    <li>180 दिनों के पश्चात व्यक्तिगत पहचान डेटा हमेशा के लिए मिटा दिया जाएगा।</li>
                  </ul>
                </div>

                <div>
                  <label className="block text-xs font-bold text-slate-700 mb-1">
                    खाता बंद करने का कारण (वैकल्पिक / Optional):
                  </label>
                  <textarea
                    rows={2}
                    value={deleteReason}
                    onChange={(e) => setDeleteReason(e.target.value)}
                    placeholder="जैसे: खेती का प्रकार बदल गया, सेवा की आवश्यकता नहीं है, आदि..."
                    className="w-full text-xs p-2.5 rounded-xl border border-slate-200 focus:border-rose-500 focus:ring-1 focus:ring-rose-500 outline-hidden"
                  />
                </div>

                {deleteError && (
                  <div className="p-3 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700 font-medium">
                    ⚠️ {deleteError}
                  </div>
                )}

                {!deleteOtpSent ? (
                  <div className="pt-2">
                    <button
                      type="button"
                      onClick={handleRequestDeleteOtp}
                      disabled={deleteLoading}
                      className="w-full py-2.5 bg-rose-600 hover:bg-rose-700 text-white rounded-xl text-xs font-bold transition-all shadow-xs flex items-center justify-center gap-2 cursor-pointer disabled:opacity-50"
                    >
                      <Key size={14} />
                      <span>{deleteLoading ? 'OTP भेज रहे हैं...' : 'OTP कोड भेजें और आगे बढ़ें'}</span>
                    </button>
                  </div>
                ) : (
                  <div className="space-y-3 pt-1 border-t border-slate-100">
                    <div>
                      <div className="flex items-center justify-between mb-1">
                        <label className="text-xs font-bold text-slate-800">
                          मोबाइल पर आया 6 अंकों का OTP दर्ज करें:
                        </label>
                        {deleteDevOtp && (
                          <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-800 border border-emerald-200">
                            डेमो कोड: {deleteDevOtp}
                          </span>
                        )}
                      </div>
                      <input
                        type="text"
                        maxLength={6}
                        value={deleteOtp}
                        onChange={(e) => setDeleteOtp(e.target.value.replace(/\D/g, ''))}
                        placeholder="123456"
                        className="w-full text-center text-lg tracking-widest font-mono font-bold p-2.5 rounded-xl border border-slate-300 focus:border-rose-500 focus:ring-2 focus:ring-rose-200 outline-hidden"
                      />
                    </div>

                    <div className="flex items-center gap-2 pt-2">
                      <button
                        type="button"
                        onClick={() => setShowDeleteModal(false)}
                        disabled={deleteLoading}
                        className="flex-1 py-2.5 bg-slate-100 hover:bg-slate-200 text-slate-700 rounded-xl text-xs font-bold transition-all cursor-pointer"
                      >
                        रद्द करें (Cancel)
                      </button>
                      <button
                        type="button"
                        onClick={handleConfirmDelete}
                        disabled={deleteLoading || deleteOtp.length !== 6}
                        className="flex-1 py-2.5 bg-rose-600 hover:bg-rose-700 text-white rounded-xl text-xs font-bold transition-all shadow-xs flex items-center justify-center gap-2 cursor-pointer disabled:opacity-50"
                      >
                        <Trash2 size={14} />
                        <span>{deleteLoading ? 'पुष्टि कर रहे हैं...' : 'पुष्टि करें और खाता बंद करें'}</span>
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
