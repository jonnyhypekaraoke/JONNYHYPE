import json, os, threading, mimetypes, re, uuid, subprocess, tempfile, shutil
from pathlib import Path
import time, unicodedata
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parent
STORE = ROOT / "cantanti.json"
PHOTO_DIR = ROOT / "foto-live"
PHOTO_MAX_BYTES = 8 * 1024 * 1024
PHOTO_MAX_COUNT = 150
VIDEO_DIR = ROOT / "video-live"
VIDEO_UPLOAD_DIR = VIDEO_DIR / ".uploads"
VIDEO_MAX_BYTES = 300 * 1024 * 1024
VIDEO_CHUNK_BYTES = 8 * 1024 * 1024
VIDEO_MAX_COUNT = 30
VIDEO_MAX_SECONDS = 60.5
VIDEO_UPLOAD_TIMES = {}
PHOTO_UPLOAD_TIMES = {}
PHOTO_CONTROL_FILE = ROOT / "foto-live-control.json"
PHOTO_CONTROL_DEFAULT = {"mode": "playing", "interval": 7000, "current": "", "text": "", "italic": False, "captions": {}, "video_current": "", "video_state": "stopped", "video_muted": False, "video_volume": 0.8, "suspended": []}
LOCK = threading.Lock()


def read_photo_control():
    try:
        data = json.loads(PHOTO_CONTROL_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid photo control")
        result = dict(PHOTO_CONTROL_DEFAULT)
        result.update({k: data.get(k, v) for k, v in PHOTO_CONTROL_DEFAULT.items()})
        if result["mode"] not in {"playing", "paused", "stopped"}:
            result["mode"] = "playing"
        result["interval"] = max(2000, min(60000, int(result["interval"])))
        result["text"] = str(result["text"])[:120]
        result["italic"] = bool(result["italic"])
        result["current"] = str(result["current"])
        suspended = result.get("suspended", [])
        if not isinstance(suspended, list): suspended = []
        result["suspended"] = list(dict.fromkeys(name for name in suspended if isinstance(name, str) and name == Path(name).name and Path(name).suffix.lower() in {".jpg", ".png", ".webp", ".mp4"}))
        result["video_current"] = str(result.get("video_current", ""))
        result["video_state"] = result.get("video_state", "stopped") if result.get("video_state") in {"playing", "paused", "stopped"} else "stopped"
        result["video_muted"] = bool(result.get("video_muted", False))
        try: result["video_volume"] = max(0.0, min(1.0, float(result.get("video_volume", 0.8))))
        except (TypeError, ValueError): result["video_volume"] = 0.8
        captions = result.get("captions", {})
        if not isinstance(captions, dict):
            captions = {}
        clean_captions = {}
        for name, caption in captions.items():
            if not isinstance(name, str) or name != Path(name).name or Path(name).suffix.lower() not in {".jpg", ".png", ".webp"}:
                continue
            if not isinstance(caption, dict):
                continue
            text = caption.get("text", "")
            if isinstance(text, str):
                clean_captions[name] = {"text": text[:120], "italic": bool(caption.get("italic", False)),
                                        "font": "Montserrat", "color": "#ffffff", "size": 30, "effect": "shadow"}
        result["captions"] = clean_captions
        return result
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        fallback = dict(PHOTO_CONTROL_DEFAULT)
        fallback["captions"] = {}
        return fallback


def write_photo_control(data):
    temp = PHOTO_CONTROL_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, PHOTO_CONTROL_FILE)


def delete_media_file(path, label):
    """Elimina davvero il file; ritenta i blocchi temporanei di Windows e restituisce errori leggibili."""
    if not path.exists():
        raise FileNotFoundError(f"{label}: il file non esiste più sul disco.")
    last_error = None
    for attempt in range(4):
        try:
            path.unlink()
            return
        except FileNotFoundError:
            raise FileNotFoundError(f"{label}: il file non esiste più sul disco.")
        except OSError as exc:
            last_error = exc
            winerror = getattr(exc, "winerror", None)
            locked = winerror in {32, 33}
            denied = isinstance(exc, PermissionError) or winerror == 5
            if (locked or denied) and attempt < 3:
                time.sleep(0.35)
                continue
            if locked:
                raise RuntimeError(f"{label} ancora in uso da un altro programma (probabilmente OBS o un'anteprima). Ferma il contenuto in OBS, attendi un secondo e riprova.") from exc
            if denied:
                raise PermissionError(f"Accesso negato durante l'eliminazione di {label}. Controlla i permessi della cartella e che il file non sia protetto.") from exc
            raise OSError(f"Errore del sistema durante l'eliminazione di {label}: {exc}") from exc
    if last_error:
        raise OSError(f"Non è stato possibile eliminare {label}: {last_error}") from last_error


def probe_video_duration(path):
    try:
        result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)], capture_output=True, text=True, timeout=20, check=True)
        duration = float(result.stdout.strip())
        if not (0 < duration <= VIDEO_MAX_SECONDS):
            raise ValueError("Il video deve durare al massimo 60 secondi.")
        return duration
    except FileNotFoundError:
        raise RuntimeError("Per ricevere video serve FFmpeg installato sul PC della regia (ffmpeg e ffprobe).")
    except (subprocess.SubprocessError, ValueError) as exc:
        if isinstance(exc, ValueError): raise
        raise ValueError("Il video non è leggibile o non è valido.")


def normalize_video(source, target):
    try:
        subprocess.run(["ffmpeg", "-y", "-i", str(source), "-t", "60", "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(target)], capture_output=True, timeout=180, check=True)
    except FileNotFoundError:
        raise RuntimeError("FFmpeg non è installato sul PC della regia.")
    except subprocess.TimeoutExpired:
        raise ValueError("Conversione video troppo lenta: riprova con un file più leggero.")
    except subprocess.CalledProcessError:
        raise ValueError("Non riesco a convertire questo video. Prova un altro MP4 o MOV.")


def write_video_job_status(status_path, state, message=""):
    """Scrive lo stato della conversione in modo atomico."""
    temp = status_path.with_suffix(status_path.suffix + ".tmp")
    temp.write_text(json.dumps({"state": state, "message": message}, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, status_path)


def finish_video_upload(source, target, status_path):
    """Converte il video fuori dalla richiesta HTTP: evita timeout del proxy durante FFmpeg."""
    try:
        normalize_video(source, target)
        with LOCK:
            videos = sorted((p for p in VIDEO_DIR.iterdir() if p.is_file() and p.suffix.lower() == ".mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in videos[VIDEO_MAX_COUNT:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        write_video_job_status(status_path, "ready", "Video pronto nella galleria NOVA.")
    except Exception:
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass
        write_video_job_status(status_path, "error", "Conversione non riuscita. Prova a inviare un MP4 più leggero.")
    finally:
        try:
            source.unlink()
        except OSError:
            pass

BOOKING_ORIGINS = {"https://jonnyhype.it", "https://www.jonnyhype.it"}
BOOKING_HOSTS = {"karaoke.jonnyhype.it"}
LOCAL_HOSTS = {"127.0.0.1:18791", "localhost:18791"}
BOOKING_TIMES = {}
EMPTY = {"palco":{"numero":"","nome":"IN ATTESA DEL CANTANTE","brano":"PRENOTA IL TUO BRANO"},"prossimi":[]}
NOVA_DEFAULT = {"action":"seduta","outfit":"sport","message":"In postazione · pronta"}

# CLASSIFICA LIVE SHOW BATTLE — archivio separato dalla coda giornaliera.
SCORE_FILE = ROOT / "classifica-live.json"
TEAM_NAMES = {"ravenna": "TEAM RAVENNA SONG FESTIVAL", "karaokisti": "TEAM KARAOKISTI"}
SCORE_DEFAULT = {
    "teams": {"ravenna": 0, "karaokisti": 0},
    "singers": {},
    "day": {"teams": {"ravenna": 0, "karaokisti": 0}, "singers": {}, "events": []},
    "history": [],
    "public_votes": {"teams": {"ravenna": 0, "karaokisti": 0}, "singers": {}, "events": {}, "active_round": None},
    "overlay": {"visible": False, "mode": "hidden", "reveal_step": 0, "results": {"partial": False, "total": False, "singles": False}}
}

def read_scoreboard():
    try:
        data = json.loads(SCORE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict): raise ValueError("invalid scoreboard")
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        data = json.loads(json.dumps(SCORE_DEFAULT))
    for key, value in SCORE_DEFAULT.items():
        data.setdefault(key, json.loads(json.dumps(value)))
    for scope in ("teams",):
        data.setdefault(scope, {})
        for team in TEAM_NAMES: data[scope].setdefault(team, 0)
    data.setdefault("day", {})
    data["day"].setdefault("teams", {})
    data["day"].setdefault("singers", {})
    data["day"].setdefault("events", [])
    for team in TEAM_NAMES: data["day"]["teams"].setdefault(team, 0)
    data.setdefault("singers", {})
    data.setdefault("history", [])
    public_votes = data.setdefault("public_votes", {"teams": {}, "singers": {}, "events": {}, "active_round": None})
    public_votes.setdefault("teams", {})
    public_votes.setdefault("singers", {})
    public_votes.setdefault("events", {})
    public_votes.setdefault("active_round", None)
    for team in TEAM_NAMES: public_votes["teams"].setdefault(team, 0)
    overlay = data.setdefault("overlay", {"visible": False, "mode": "hidden", "reveal_step": 0, "results": {}})
    results = overlay.setdefault("results", {})
    for level in ("partial", "total", "singles"): results.setdefault(level, False)
    return data

def write_scoreboard(data):
    temp = SCORE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, SCORE_FILE)


PAGE = r"""<!doctype html>
<html lang="it"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>JONNYHYPE — Regia cantanti</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#071321;color:#edf7ff;font:17px Arial}
main{max-width:1050px;margin:auto;padding:25px}
h1{color:#edca7a}h2{font-size:22px}
section{background:#10283b;border:1px solid #286986;border-radius:12px;padding:20px;margin:20px 0}
form{display:flex;gap:10px;flex-wrap:wrap}
input{min-width:130px;flex:1;background:#061420;color:white;border:1px solid #43849e;border-radius:6px;padding:13px;font-size:17px}
input.num{flex:0 0 90px;min-width:70px}
button{padding:12px 16px;border:0;border-radius:6px;background:#2dbcf1;color:#021421;font-weight:bold;font-size:16px;cursor:pointer}
button:disabled{opacity:.45;cursor:wait}
.next{background:#edca7a;font-size:21px;margin-top:18px}
.done{background:#286044;color:#eafff0;margin:18px 0 0 8px}
.return{background:#b77b39;color:#fff;margin:18px 0 0 8px}
.row{display:flex;align-items:center;gap:10px;padding:14px 0;border-bottom:1px solid #285069}
.details{flex:1;min-width:0;overflow-wrap:anywhere}
.song{display:block;color:#afcddd;margin-top:7px}
.actions{display:flex;gap:6px;flex-wrap:wrap}
.actions button{padding:9px}
.nova-controls form{margin-bottom:12px}.nova-actions{gap:8px}.nova-actions button{background:linear-gradient(180deg,#29c6ed,#1689bd);color:#041522}.nova-controls a{color:#8beaff}
#status{color:#afdfff;min-height:24px}
small{color:#afcddd}
.photo-gallery{display:grid;grid-template-columns:repeat(auto-fill,minmax(145px,1fr));gap:12px;margin:12px 0}
.photo-card{min-width:0;background:#071b2b;border:2px solid #285069;border-radius:9px;padding:8px}
.photo-card.is-current{border-color:#2dbcf1;box-shadow:0 0 0 1px #2dbcf1}
.photo-card img,.photo-card video{display:block;width:100%;height:120px;object-fit:cover;border-radius:5px;background:#020a11}
.photo-card .photo-name{display:block;font-size:12px;color:#afcddd;overflow-wrap:anywhere;margin:7px 0}
.photo-card .photo-current{color:#7de4ff;font-size:12px;font-weight:bold;min-height:17px}
.photo-card .actions{display:grid;grid-template-columns:1fr;gap:6px}
.photo-card .photo-caption-input{display:block;width:100%;min-height:58px;resize:vertical;margin:8px 0 5px;background:#061420;color:white;border:1px solid #43849e;border-radius:6px;padding:8px;font:13px Arial,sans-serif}
.photo-card .photo-caption-italic{display:flex;align-items:center;gap:6px;margin:5px 0 8px;font-size:12px;color:#d7edf8}
.photo-card .photo-caption-italic input{min-width:0;flex:0 0 auto}
.photo-card .photo-caption-italic{justify-content:space-between}
.photo-card button{font-size:12px;padding:8px 5px}
.photo-card .photo-remove{background:#a94343;color:white}
@media(max-width:650px){.photo-gallery{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:650px){.row{flex-wrap:wrap}.actions{width:100%}}
.scoreboard-controls{border-color:#d6aa52!important;background:linear-gradient(145deg,#171b26,#0c1019)!important}
.score-form,.score-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:12px 0}
.score-form label{font-size:14px;color:#d9e7ef}
.score-form select,.score-form input{min-width:190px;flex:0 1 220px;background:#061420;color:white;border:1px solid #43849e;border-radius:6px;padding:12px;font-size:15px}
#scoreAndDone{background:linear-gradient(180deg,#f4d78a,#bd8c36);color:#17120a}
.score-actions button{background:#263b50;color:#fff}
.score-actions .score-danger{background:#923f48;color:white}
.done{display:none!important}
.score-totals{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin:14px 0}
.score-total{border:1px solid #b68b43;border-radius:8px;padding:12px;background:#090e17}
.score-total strong{display:block;color:#f1d18a;font-size:14px}
.score-total span{font-size:28px;font-weight:900}
@media(max-width:650px){.score-totals{grid-template-columns:1fr}}

</style>
<main>
<h1>JONNYHYPE · REGIA</h1>
<div id="status">Collegamento in corso…</div>
<section>
<h2>Sul palco</h2>
<form id="stageForm">
<input id="stageNum" class="num" aria-label="Numero" placeholder="N°">
<input id="stageName" aria-label="Nome sul palco" placeholder="Nome">
<input id="stageSong" aria-label="Brano sul palco" placeholder="Brano">
<button>Salva sul palco</button>
</form>
<button id="next" class="next">PROSSIMO SUL PALCO →</button>
<button id="return" class="return">RIMANDA IN CODA ↩</button>
<button id="done" class="done">CANTATO ✓</button>
<p><small>Il primo della coda passa sul palco. OBS si aggiorna automaticamente.</small></p>
</section>
<section>
<h2>Aggiungi alla coda</h2>
<form id="addForm">
<input id="newName" placeholder="Nome cantante" required maxlength="150">
<input id="newSong" placeholder="Brano" required maxlength="250">
<select id="newTeam" aria-label="Squadra cantante"><option value="ravenna">Team Ravenna Song Festival</option><option value="karaokisti">Team Karaokeisti</option></select>
<button>Aggiungi cantante</button>
</form>
</section>
<section>
<h2 id="queueTitle">Coda cantanti</h2>
<div id="queue"></div>
</section>
<section class="nova-controls">
<h2>NOVA · STANZA LIVE</h2>
<p><small>Nova ha 18 anni. I comandi aggiornano la scena senza voce.</small></p>
<form id="novaCommandForm">
<input id="novaCommand" placeholder="Scrivi: alzati, siediti, cammina, vai a cambiarti" maxlength="120" aria-label="Comando per Nova">
<button>Invia comando</button>
</form>
<div class="actions nova-actions">
<button type="button" data-nova="seduta">Siediti in postazione</button>
<button type="button" data-nova="alzati">Alzati</button>
<button type="button" data-nova="cammina">Cammina per casa</button>
<button type="button" data-nova="cambiarsi">Vai a cambiarti</button>
</div>
<p><small>Anteprima stanza: <a href="/nova-room.html" target="_blank" rel="noopener">apri la camera di Nova</a></small></p>
</section>

<section id="scoreboardControls" class="scoreboard-controls">
 <h2>SHOW BATTLE · CLASSIFICA LIVE</h2>
 <p><small>Assegna i punti al cantante sul palco al termine del brano. I totali generali restano archiviati anche dopo l'azzeramento della giornata.</small></p>
 <div class="score-form">
  <label for="stageTeam">Squadra sul palco</label>
  <select id="stageTeam"><option value="ravenna">TEAM RAVENNA SONG FESTIVAL</option><option value="karaokisti">TEAM KARAOKISTI</option></select>
  <label for="scorePoints">Punti da assegnare</label>
  <input id="scorePoints" type="number" min="0" step="1" value="" placeholder="Inserisci punti">
  <button type="button" id="scoreAndDone">ASSEGNA PUNTI + CANTATO</button>
 </div>
 <div class="score-totals" id="scoreTotals">Caricamento classifica…</div>
 <h3>VOTI DEL PUBBLICO · SEPARATI DAI PUNTI UFFICIALI</h3>
 <div class="score-totals" id="publicVoteTotals">Caricamento voti…</div>
 <div class="score-actions">
  <button type="button" id="togglePartialResults">MOSTRA RISULTATI PARZIALI</button>
  <button type="button" id="toggleTotalResults">MOSTRA RISULTATI TOTALI</button>
  <button type="button" id="toggleSinglesResults">MOSTRA CLASSIFICA SINGOLI</button>
  <button type="button" id="scorePrepare">PREPARA GRAFICA</button>
  <button type="button" id="scoreReveal">AVVIA REVEAL</button>
  <button type="button" id="scorePause">PAUSA</button>
  <button type="button" id="scoreNext">PROSSIMO</button>
  <button type="button" id="scoreHide">NASCONDI</button>
  <button type="button" id="scoreResetDay" class="score-danger">AZZERA GIORNATA</button>
 </div>
 <p><small>AZZERA GIORNATA cancella solo i punti della serata. La CLASSIFICA GENERALE e lo storico non vengono cancellati.</small></p>
</section>
<section id="photoControls">
 <h2>FOTO LIVE · CONTROLLO OBS</h2><p id="photoStatus"><small>Caricamento stato fotografie…</small></p>
 <div class="actions" style="margin:12px 0">
  <button type="button" id="photoPause">PAUSA FOTO</button><button type="button" id="photoResume">RIPRENDI</button><button type="button" id="photoStop">STOP FOTO</button>
  <button type="button" id="photoDelete" style="background:#a94343;color:white">ELIMINA FOTO IN ONDA</button>
 </div>
 <h3 style="margin:18px 0 8px">VIDEO LIVE · MP4 E MOV</h3>
 <p><small>Video fino a 60 secondi. NOVA li converte in MP4 H.264/AAC per OBS, mantenendo l'audio. Massimo 300 MB per invio.</small></p>
 <div class="actions" style="margin:10px 0"><button type="button" id="videoPause">PAUSA VIDEO</button><button type="button" id="videoResume">RIPRENDI VIDEO</button><button type="button" id="videoStop">STOP VIDEO</button><button type="button" id="videoMute">DISATTIVA AUDIO</button></div>
 <div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:12px 0"><label for="videoVolume">Volume video</label><input id="videoVolume" type="range" min="0" max="100" value="80" style="max-width:240px;min-width:130px;flex:0 1 240px"></div>
 <p id="videoStatus"><small>Nessun video in riproduzione.</small></p>
 <h3 style="margin:18px 0 8px">FOTOGRAFIE E VIDEO RICEVUTI</h3>
 <div class="actions" style="display:flex;gap:8px;flex-wrap:wrap;margin:10px 0">
  <button type="button" id="galleryActive" aria-pressed="true">GALLERIA PRINCIPALE</button>
  <button type="button" id="gallerySuspended" aria-pressed="false" style="background:#536b7c;color:white">MESSI DA PARTE</button>
 </div>
 <p id="photoGalleryInfo"><small>Caricamento fotografie…</small></p>
 <div id="photoGallery" class="photo-gallery" aria-live="polite"></div>
 <div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:14px 0"><label for="photoInterval">Velocità cambio foto</label>
 <select id="photoInterval" style="background:#061420;color:white;border:1px solid #43849e;border-radius:6px;padding:10px;font-size:16px">
 <option value="3000">3 secondi</option><option value="5000">5 secondi</option><option value="7000">7 secondi</option><option value="10000">10 secondi</option><option value="15000">15 secondi</option><option value="20000">20 secondi</option><option value="30000">30 secondi</option></select></div>
 <div class="actions"><button type="button" id="photoSave">SALVA VELOCITÀ</button></div>
 <p><small>Per ogni fotografia trovi il suo campo testo nella relativa miniatura. Scrivi la dedica, scegli eventualmente il corsivo e premi SALVA TESTO. Il testo resta associato solo a quella fotografia.</small></p>
 <p><small>Le nuove foto continuano ad arrivare anche quando la proiezione è in pausa o in stop.</small></p>
</section>
<small>La coda viene salvata sul computer. Nell’overlay appaiono i primi tre prossimi cantanti.</small>
</main>
<script>
let state, busy=false;
const $=id=>document.getElementById(id);
function status(message,error=false){
 $('status').textContent=message;
 $('status').style.color=error?'#ffaaa2':'#afdfff';
}

// CLASSIFICA LIVE: archivio generale indipendente da cantanti.json.
let scoreboard=null;
const teamLabel=id=>id==='ravenna'?'TEAM RAVENNA SONG FESTIVAL':'TEAM KARAOKISTI';
async function refreshScoreboard(){
 try{
  const response=await fetch('/api/scoreboard',{cache:'no-store'});
  if(!response.ok)throw Error('Classifica non raggiungibile');
  scoreboard=await response.json();
  const totals=$('scoreTotals');
  totals.replaceChildren();
  for(const id of ['ravenna','karaokisti']){
   const card=document.createElement('div');card.className='score-total';
   const title=document.createElement('strong');title.textContent=teamLabel(id)+' · PUNTI UFFICIALI MANUALI';
   const value=document.createElement('span');value.textContent=(scoreboard.teams?.[id]||0)+' PUNTI';
   const day=document.createElement('small');day.textContent='Serata: '+(scoreboard.day?.teams?.[id]||0)+' punti ufficiali';
   card.append(title,value,day);totals.append(card);
  }
  const publicTotals=$('publicVoteTotals');publicTotals.replaceChildren();
  const publicVotes=scoreboard.public_votes||{teams:{},singers:{}};
  for(const id of ['ravenna','karaokisti']){
   const card=document.createElement('div');card.className='score-total';
   const title=document.createElement('strong');title.textContent=teamLabel(id)+' · VOTI PUBBLICO';
   const value=document.createElement('span');value.textContent=(publicVotes.teams?.[id]||0)+' VOTI';
   card.append(title,value);publicTotals.append(card);
  }
  const singerCard=document.createElement('div');singerCard.className='score-total';
  const singerTitle=document.createElement('strong');singerTitle.textContent='VOTI SINGOLI CANTANTI';
  const singerValue=document.createElement('span');singerValue.textContent=Object.values(publicVotes.singers||{}).reduce((sum,s)=>sum+(Number(s.votes)||0),0)+' VOTI';
  singerCard.append(singerTitle,singerValue);publicTotals.append(singerCard);
  const visibility=scoreboard.overlay?.results||{};
  for(const [id,level,label] of [['togglePartialResults','partial','RISULTATI PARZIALI'],['toggleTotalResults','total','RISULTATI TOTALI'],['toggleSinglesResults','singles','CLASSIFICA SINGOLI']]){
   const button=$(id);if(button)button.textContent=(visibility[level]?'NASCONDI ':'MOSTRA ')+label;
  }
 }catch(e){$('scoreTotals').textContent='Classifica non disponibile: '+e.message;}
}
async function scoreCommand(action,extra={}){
 const response=await fetch('/api/scoreboard',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action,...extra})});
 const data=await response.json().catch(()=>({}));
 if(!response.ok)throw Error(data.error||'Operazione classifica non riuscita');
 scoreboard=data;await refreshScoreboard();return data;
}
$('scoreAndDone').onclick=async()=>{
 if(!state||busy)return;
 const singer=state.palco;
 const points=Number($('scorePoints').value);
 const team=$('stageTeam').value;
 if(!singer?.nome||singer.nome==='IN ATTESA DEL CANTANTE'){status('Non c’è un cantante sul palco.',true);return;}
 if($('scorePoints').value.trim()===''||!Number.isInteger(points)||points<0){status('Inserisci un punteggio intero valido.',true);return;}
 try{
  await scoreCommand('assign',{team,singer:{numero:singer.numero||'',nome:singer.nome,brano:singer.brano||''},points});
  await change(()=>{state.palco={numero:'',nome:'IN ATTESA DEL CANTANTE',brano:'PRENOTA IL TUO BRANO'};});
  status('Punti assegnati a '+singer.nome+' · '+points+' punti a '+teamLabel(team)+'.');
 }catch(e){status(e.message,true);}
};
$('scorePrepare').onclick=()=>scoreCommand('prepare').catch(e=>status(e.message,true));
$('scoreReveal').onclick=()=>scoreCommand('reveal').catch(e=>status(e.message,true));
$('scorePause').onclick=()=>scoreCommand('pause').catch(e=>status(e.message,true));
$('scoreNext').onclick=()=>scoreCommand('next').catch(e=>status(e.message,true));
$('scoreHide').onclick=()=>scoreCommand('hide').catch(e=>status(e.message,true));
async function toggleResultVisibility(level,button,label){
 const current=!!scoreboard?.overlay?.results?.[level];
 try{await scoreCommand('set_result_visibility',{level,visible:!current});button.textContent=(!current?'NASCONDI ':'MOSTRA ')+label;}
 catch(e){status(e.message,true);}
}
$('togglePartialResults').onclick=()=>toggleResultVisibility('partial',$('togglePartialResults'),'RISULTATI PARZIALI');
$('toggleTotalResults').onclick=()=>toggleResultVisibility('total',$('toggleTotalResults'),'RISULTATI TOTALI');
$('toggleSinglesResults').onclick=()=>toggleResultVisibility('singles',$('toggleSinglesResults'),'CLASSIFICA SINGOLI');
$('scoreResetDay').onclick=()=>{if(confirm('Azzerare i punti della giornata? La classifica generale resterà intatta.'))scoreCommand('reset_day').catch(e=>status(e.message,true));};
refreshScoreboard();setInterval(refreshScoreboard,2500);
async function load(){
 const response=await fetch('/api/state',{cache:'no-store'});
 if(!response.ok)throw Error('Caricamento non riuscito');
 state=await response.json();render();
}
async function refresh(){
 if(busy)return;
 try{
  const response=await fetch('/api/state',{cache:'no-store'});
  if(!response.ok)throw Error('Aggiornamento non riuscito');
  const fresh=await response.json();
  if(JSON.stringify(fresh)!==JSON.stringify(state)){
   state=fresh;
   const focused=document.activeElement;
   const editing=['stageNum','stageName','stageSong'].includes(focused?.id);
   const values=editing?Object.fromEntries(['stageNum','stageName','stageSong'].map(id=>[id,$(id).value])):null;
   render();
   if(editing){$(focused.id).value=values[focused.id];$(focused.id).focus();}
  }
 }catch(error){status('Riconnessione in corso…',true);}
}
function render(){
 const p=state.palco;
 $('stageNum').value=p.numero||'';
 $('stageName').value=p.nome||'';
 $('stageSong').value=p.brano||'';
  if($('stageTeam'))$('stageTeam').value=p.team||$('stageTeam').value||'ravenna';
 $('queueTitle').textContent='Coda cantanti ('+state.prossimi.length+')';
 $('done').disabled=!p.numero&&p.nome==='IN ATTESA DEL CANTANTE';
 $('return').disabled=!p.numero&&p.nome==='IN ATTESA DEL CANTANTE';
 $('queue').replaceChildren();
 if(!state.prossimi.length)$('queue').textContent='Nessun cantante in coda.';
 state.prossimi.forEach((person,index)=>{
  const row=document.createElement('div');row.className='row';
  const details=document.createElement('div');details.className='details';
  const name=document.createElement('strong');
  name.textContent=person.numero+' · '+person.nome;
  const song=document.createElement('span');song.className='song';song.textContent=person.brano;
   details.append(name,song);
   if(person.team){const team=document.createElement('span');team.className='song';team.textContent=person.team==='ravenna'?'TEAM RAVENNA SONG FESTIVAL':'TEAM KARAOKISTI';details.append(team);}
   if(person.dedica){const note=document.createElement('span');note.className='song';note.textContent='Dedica: '+person.dedica;details.append(note);}
  const actions=document.createElement('div');actions.className='actions';
  [['↑','Sposta prima',()=>{if(index>0)[state.prossimi[index-1],state.prossimi[index]]=[state.prossimi[index],state.prossimi[index-1]];}],
   ['↓','Sposta dopo',()=>{if(index<state.prossimi.length-1)[state.prossimi[index+1],state.prossimi[index]]=[state.prossimi[index],state.prossimi[index+1]];}],
   ['Modifica','Modifica cantante',()=>{
     const nome=prompt('Nome cantante',person.nome);if(nome===null)return;
     const brano=prompt('Brano',person.brano);if(brano===null)return;
      person.nome=nome;person.brano=brano;
      const dedica=prompt('Dedica (facoltativa)',person.dedica||'');if(dedica===null)return;
      person.dedica=dedica;
   }],
   ['Elimina','Elimina cantante',()=>{if(confirm('Eliminare '+person.nome+' dalla coda?'))state.prossimi.splice(index,1);}]
  ].forEach(([label,title,action])=>{
   const button=document.createElement('button');
   button.textContent=label;button.title=title;
   button.onclick=()=>change(action);actions.append(button);
  });
  row.append(details,actions);$('queue').append(row);
 });
 $('next').disabled=!state.prossimi.length;
}
async function change(action){
 if(busy||!state)return;
 busy=true;const previous=JSON.stringify(state);
 document.querySelectorAll('button').forEach(b=>b.disabled=true);
 try{
  action();
  const response=await fetch('/api/state',{
   method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(state)
  });
  if(!response.ok)throw Error('Salvataggio non riuscito');
  status('Salvato · OBS riceve gli aggiornamenti automaticamente.');
 }catch(error){
  state=JSON.parse(previous);
  status('Errore: '+error.message+'. Verifica che il servizio sia attivo.',true);
 }finally{
  busy=false;render();
  document.querySelectorAll('button').forEach(b=>b.disabled=false);
  $('next').disabled=!state.prossimi.length;
  $('done').disabled=!state.palco.numero&&state.palco.nome==='IN ATTESA DEL CANTANTE';
  $('return').disabled=!state.palco.numero&&state.palco.nome==='IN ATTESA DEL CANTANTE';
 }
}
$('addForm').onsubmit=event=>{
 event.preventDefault();
 const nome=$('newName').value.trim(),brano=$('newSong').value.trim();
 if(!nome||!brano)return;
 change(()=>{
  const numeri=[state.palco,...state.prossimi].map(p=>parseInt(p.numero,10)||0);
  const numero=String(Math.max(0,...numeri)+1).padStart(2,'0');
  state.prossimi.push({numero,nome,brano,team:$('newTeam').value});
 }).then(()=>{if(!busy){$('newName').value='';$('newSong').value='';$('newName').focus();}});
};
$('stageForm').onsubmit=event=>{
 event.preventDefault();
 const palco={numero:$('stageNum').value.trim(),nome:$('stageName').value.trim(),brano:$('stageSong').value.trim(),team:$('stageTeam').value};
 change(()=>{state.palco=palco;});
};
$('next').onclick=()=>{if(state?.prossimi.length)change(()=>{state.palco=state.prossimi.shift();});};
$('done').onclick=()=>change(()=>{state.palco={numero:'',nome:'IN ATTESA DEL CANTANTE',brano:'PRENOTA IL TUO BRANO'};});
$('return').onclick=()=>change(()=>{
 state.prossimi.unshift({...state.palco});
 state.palco={numero:'',nome:'IN ATTESA DEL CANTANTE',brano:'PRENOTA IL TUO BRANO'};
});
function commandNova(action){
 if(!state||busy)return;
 change(()=>{
  if(!state.nova)state.nova={action:'seduta',outfit:'sport',message:'In postazione · pronta'};
  if(action==='cambiarsi'){
   state.nova.outfit=state.nova.outfit==='sport'?'casa':'sport';
   state.nova.action='cambiarsi';state.nova.message='Un attimo… sta scegliendo un altro outfit';
  }else{
   state.nova.action=action;
   state.nova.message=action==='seduta'?'In postazione · pronta':action==='alzati'?'Si è alzata': 'Sta facendo due passi per casa';
  }
 }).then(()=>{
  if(action==='cambiarsi')setTimeout(()=>{
   if(!state||state.nova?.action!=='cambiarsi')return;
   commandNova('seduta');
  },2600);
 });
}
document.querySelectorAll('[data-nova]').forEach(button=>button.onclick=()=>commandNova(button.dataset.nova));
$('novaCommandForm').onsubmit=event=>{
 event.preventDefault();const value=$('novaCommand').value.trim().toLocaleLowerCase('it');
 if(!value)return;
 let action=null;
 if(/cambi|vestit|outfit|armadio/.test(value))action='cambiarsi';
 else if(/cammin|gira|passegg|due passi/.test(value))action='cammina';
 else if(/alz|in piedi|su un attimo/.test(value))action='alzati';
 else if(/sied|sedut|postazione|torna/.test(value))action='seduta';
 if(!action){status('Comando non riconosciuto. Prova: alzati, siediti, cammina o vai a cambiarti.',true);return;}
 $('novaCommand').value='';commandNova(action);
};
// Controlli FOTO LIVE collegati all'API locale già esistente.
let photoControl={mode:'playing',interval:7000,current:'',text:'',italic:false};
let photoItems=[],suspendedItems=[],galleryView='active',selectedPhoto='';
async function photoCommand(payload){
 const response=await fetch('/api/photos/control',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
 const data=await response.json().catch(()=>({}));if(!response.ok)throw Error(data.error||'Comando foto non riuscito');
 photoControl=data.control||photoControl;
 await refreshPhotoControl();
 return data;
}
function setControlButton(id,active){
 const button=$(id);if(!button)return;
 button.style.background=active?'#2dbcf1':'#536b7c';
 button.style.color=active?'#021421':'white';
 button.setAttribute('aria-pressed',String(!!active));
}
function renderPhotoStatus(){
 const mode=photoControl.mode==='paused'?'IN PAUSA':photoControl.mode==='stopped'?'FERMO':'IN RIPRODUZIONE';
 $('photoStatus').textContent='Stato: '+mode+' · Foto attualmente in onda: '+(photoControl.current||'nessuna');
 const editingInterval=$('photoInterval')===document.activeElement;
 if(!editingInterval)$('photoInterval').value=String(photoControl.interval||7000);
 $('photoDelete').disabled=!photoControl.current;
 setControlButton('photoPause',photoControl.mode==='paused');
 setControlButton('photoResume',photoControl.mode==='playing');
 setControlButton('photoStop',photoControl.mode==='stopped');
}
function renderPhotoGallery(force=false){
 const gallery=$('photoGallery');
 // Mantieni il contenuto solo mentre si sta modificando un campo, non quando
 // il focus resta sul pulsante ELIMINA dopo il clic.
 const active=gallery.contains(document.activeElement)?document.activeElement:null;
 if(!force && active && (active.tagName==='TEXTAREA' || (active.tagName==='INPUT' && active.type==='checkbox')))return;
 gallery.replaceChildren();
 const visibleItems=galleryView==='suspended'?suspendedItems:photoItems;
 const photoCount=visibleItems.filter(x=>x.type!=='video').length,videoCount=visibleItems.filter(x=>x.type==='video').length;
 $('photoGalleryInfo').textContent=galleryView==='suspended'?'Contenuti messi da parte: '+photoCount+' fotografie · '+videoCount+' video.':'Galleria principale: '+photoCount+' fotografie · '+videoCount+' video.';
 if(selectedPhoto&&!visibleItems.some(p=>p.name===selectedPhoto))selectedPhoto='';
 $('galleryActive').setAttribute('aria-pressed',String(galleryView==='active'));$('gallerySuspended').setAttribute('aria-pressed',String(galleryView==='suspended'));$('galleryActive').style.background=galleryView==='active'?'#2dbcf1':'#536b7c';$('galleryActive').style.color=galleryView==='active'?'#021421':'white';$('gallerySuspended').style.background=galleryView==='suspended'?'#2dbcf1':'#536b7c';$('gallerySuspended').style.color=galleryView==='suspended'?'#021421':'white';
 for(const item of visibleItems){
  const isVideo=item.type==='video';const card=document.createElement('div');card.className='photo-card'+((isVideo?item.name===photoControl.video_current:item.name===photoControl.current)?' is-current':'');
  let preview;if(isVideo){preview=document.createElement('video');preview.src=item.url+'?v='+encodeURIComponent(item.updated||'');preview.muted=true;preview.playsInline=true;preview.preload='metadata';}else{preview=document.createElement('img');preview.src=item.url+'?v='+encodeURIComponent(item.updated||'');preview.alt='Anteprima fotografia';preview.loading='lazy';}
  const name=document.createElement('span');name.className='photo-name';name.textContent=item.name;
  const current=document.createElement('div');current.className='photo-current';current.textContent=isVideo?(item.name===photoControl.video_current?'VIDEO IN ONDA':'VIDEO'):(item.name===photoControl.current?'FOTO IN ONDA':'');
  const actions=document.createElement('div');actions.className='actions';
  if(isVideo){
   const play=document.createElement('button');play.type='button';play.textContent=item.name===photoControl.video_current&&photoControl.video_state==='playing'?'VIDEO IN ONDA':'RIPRODUCI VIDEO';play.disabled=galleryView==='suspended'||(item.name===photoControl.video_current&&photoControl.video_state==='playing');play.onclick=()=>photoCommand({action:'video_play',name:item.name}).then(()=>status('Video inviato a OBS.')).catch(e=>status(e.message,true));
   const del=document.createElement('button');del.type='button';del.className='photo-remove';del.textContent='ELIMINA';del.onclick=async()=>{
    if(!confirm('Eliminare definitivamente questo video?'))return;
    del.disabled=true;del.textContent='ELIMINAZIONE…';
    try{
     // Rilascia prima il file: il player HTML della miniatura può mantenerlo
     // aperto su Windows anche se OBS è chiuso.
     gallery.querySelectorAll('video').forEach(video=>{try{video.pause();video.removeAttribute('src');video.querySelectorAll('source').forEach(source=>source.remove());video.load();}catch(_){}});
     const card=del.closest('.photo-card');if(card)card.remove();
     await new Promise(resolve=>setTimeout(resolve,250));
     await photoCommand({action:'delete',name:item.name});
     renderPhotoGallery(true);
     status('Video eliminato.');
    }catch(e){del.disabled=false;del.textContent='ELIMINA';await refreshPhotoControl();status(e.message,true);}
   };
   const park=document.createElement('button');park.type='button';park.textContent=galleryView==='suspended'?'RIPRISTINA':'METTI DA PARTE';park.onclick=()=>photoCommand({action:galleryView==='suspended'?'restore':'suspend',name:item.name}).then(()=>status(galleryView==='suspended'?'Video ripristinato nella galleria.':'Video messo da parte.')).catch(e=>status(e.message,true));
   actions.append(play,park,del);card.append(preview,name,current,actions);
  }else{
   const caption=document.createElement('textarea');caption.className='photo-caption-input';caption.maxLength=120;caption.rows=2;caption.placeholder='Scrivi qui il testo per QUESTA foto…';caption.value=item.caption_text||'';
   const italicLabel=document.createElement('label');italicLabel.className='photo-caption-italic';const italic=document.createElement('input');italic.type='checkbox';italic.checked=!!item.caption_italic;italicLabel.append(italic,document.createTextNode('Testo in corsivo'));
   const fixed=document.createElement('div');fixed.className='photo-caption-italic';fixed.textContent='Stile fisso: Montserrat · bianco · 30 px · ombra';
   const show=document.createElement('button');show.type='button';show.textContent=item.name===photoControl.current?'FOTO IN ONDA':'METTI IN ONDA';show.disabled=galleryView==='suspended'||item.name===photoControl.current;show.onclick=()=>photoCommand({action:'displayed',name:item.name}).then(()=>{selectedPhoto=item.name;status('Foto selezionata per la messa in onda.');}).catch(e=>status(e.message,true));
   const save=document.createElement('button');save.type='button';save.textContent='SALVA TESTO';save.onclick=async()=>{try{await photoCommand({action:'caption',name:item.name,text:caption.value,italic:italic.checked});const saved=photoItems.find(p=>p.name===item.name);if(saved){saved.caption_text=caption.value.trim();saved.caption_italic=!!italic.checked;}status(caption.value.trim()?'Testo salvato per questa fotografia.':'Testo cancellato da questa fotografia.');renderPhotoGallery(true);}catch(e){status(e.message,true);}};
   const del=document.createElement('button');del.type='button';del.className='photo-remove';del.textContent='ELIMINA';del.onclick=async()=>{if(!confirm('Eliminare definitivamente questa fotografia?'))return;try{await photoCommand({action:'delete',name:item.name});if(selectedPhoto===item.name)selectedPhoto='';status('Fotografia eliminata.');}catch(e){status(e.message,true);}};
   const park=document.createElement('button');park.type='button';park.textContent=galleryView==='suspended'?'RIPRISTINA':'METTI DA PARTE';park.onclick=()=>photoCommand({action:galleryView==='suspended'?'restore':'suspend',name:item.name}).then(()=>status(galleryView==='suspended'?'Fotografia ripristinata nella galleria.':'Fotografia messa da parte.')).catch(e=>status(e.message,true));
   actions.append(show,save,park,del);card.append(preview,name,current,caption,italicLabel,fixed,actions);
  }
  gallery.append(card);
 }
}
$('galleryActive').onclick=()=>{galleryView='active';renderPhotoGallery(true);};
$('gallerySuspended').onclick=()=>{galleryView='suspended';renderPhotoGallery(true);};
async function refreshPhotoControl(){try{const response=await fetch('/api/photos?v='+Date.now(),{cache:'no-store'});if(!response.ok)throw Error();
 const data=await response.json();photoItems=Array.isArray(data.photos)?data.photos:[];suspendedItems=Array.isArray(data.suspended)?data.suspended:[];if(data.control)photoControl=data.control;renderPhotoStatus();renderPhotoGallery();renderVideoStatus();}
 catch(error){$('photoStatus').textContent='Controllo foto non raggiungibile.';$('photoGalleryInfo').textContent='Impossibile caricare le fotografie.';}}
function renderVideoStatus(){const st=photoControl.video_state||'stopped';$('videoStatus').textContent=st==='playing'?'Video in onda: '+(photoControl.video_current||'')+' · audio '+(photoControl.video_muted?'muto':Math.round((photoControl.video_volume??0.8)*100)+'%'):st==='paused'?'Video in pausa: '+(photoControl.video_current||''):'Nessun video in riproduzione.';$('videoMute').textContent=photoControl.video_muted?'AUDIO OFF':'AUDIO ON';if(document.activeElement!==$('videoVolume'))$('videoVolume').value=String(Math.round((photoControl.video_volume??0.8)*100));setControlButton('videoPause',st==='paused');setControlButton('videoResume',st==='playing');setControlButton('videoStop',st==='stopped');setControlButton('videoMute',!photoControl.video_muted);}
$('videoPause').onclick=()=>photoCommand({action:'video_pause'}).catch(e=>status(e.message,true));
$('videoResume').onclick=()=>photoCommand({action:'video_resume'}).catch(e=>status(e.message,true));
$('videoStop').onclick=()=>photoCommand({action:'video_stop'}).catch(e=>status(e.message,true));
$('videoMute').onclick=()=>photoCommand({action:'video_audio',muted:!photoControl.video_muted,volume:photoControl.video_volume??0.8}).catch(e=>status(e.message,true));
$('videoVolume').onchange=()=>photoCommand({action:'video_audio',muted:photoControl.video_muted,volume:Number($('videoVolume').value)/100}).catch(e=>status(e.message,true));
$('photoPause').onclick=()=>photoCommand({action:'pause'}).catch(e=>status(e.message,true));
$('photoResume').onclick=()=>photoCommand({action:'resume'}).catch(e=>status(e.message,true));
$('photoStop').onclick=()=>photoCommand({action:'stop'}).catch(e=>status(e.message,true));
$('photoDelete').onclick=async()=>{const name=photoControl.current;if(!name||!confirm('Eliminare definitivamente la foto attualmente in onda?'))return;
 try{await photoCommand({action:'delete',name});status('Foto eliminata.');}catch(e){status(e.message,true);}};
$('photoSave').onclick=()=>photoCommand({action:'settings',interval:Number($('photoInterval').value)})
 .then(()=>status('Velocità di cambio foto salvata.')).catch(e=>status(e.message,true));
refreshPhotoControl();setInterval(refreshPhotoControl,2000);
load().then(()=>status('Pannello pronto · coda salvata sul computer.'))
.catch(error=>status('Servizio non disponibile: '+error.message,true));
setInterval(refresh,1500);
</script></html>"""

def read_state():
    if STORE.exists():
        state = json.loads(STORE.read_text(encoding="utf-8"))
    else:
        state = json.loads(json.dumps(EMPTY))
    state.setdefault("nova", json.loads(json.dumps(NOVA_DEFAULT)))
    return state

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def send_data(self, data, content_type="application/json; charset=utf-8", status=200, headers=None):
        if not isinstance(data, bytes):
            data = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        host = self.headers.get("Host", "").lower()
        if path == "/api/videos/status":
            origin = self.headers.get("Origin", "")
            if origin not in BOOKING_ORIGINS or host not in BOOKING_HOSTS:
                self.send_error(403)
                return
            from urllib.parse import parse_qs, urlsplit
            name = parse_qs(urlsplit(self.path).query).get("name", [""])[0]
            if not isinstance(name, str) or name != Path(name).name or Path(name).suffix.lower() != ".mp4":
                self.send_data('{"error":"Video non valido."}', status=400, headers={"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
                return
            status_path = VIDEO_DIR / (name + ".status.json")
            try:
                status = json.loads(status_path.read_text(encoding="utf-8"))
                self.send_data(json.dumps(status, ensure_ascii=False), headers={"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
            except FileNotFoundError:
                self.send_data('{"error":"Stato video non trovato."}', status=404, headers={"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
            except (OSError, ValueError, json.JSONDecodeError):
                self.send_data('{"error":"Stato video non disponibile."}', status=500, headers={"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
            return
        if host not in LOCAL_HOSTS:
            self.send_error(404)
            return
        if path == "/api/scoreboard":
            with LOCK:
                self.send_data(json.dumps(read_scoreboard(), ensure_ascii=False))
        elif path in ("/", "/controllo"):
            self.send_data(PAGE, "text/html; charset=utf-8")
        elif path == "/api/health":
            self.send_data('{"app":"jonnyhype"}')
        elif path == "/api/state":
            with LOCK:
                self.send_data(json.dumps(read_state(), ensure_ascii=False))
        elif path == "/api/photos":
            with LOCK:
                PHOTO_DIR.mkdir(parents=True, exist_ok=True)
                control = read_photo_control()
                suspended_names = set(control.get("suspended", []))
                active_payload = []
                suspended_payload = []
                photos = sorted((p for p in PHOTO_DIR.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".png", ".webp"}), key=lambda p: p.stat().st_mtime, reverse=True)
                for photo in photos:
                    caption = control["captions"].get(photo.name, {})
                    item = {"name": photo.name, "url": "/foto-live/" + photo.name, "type": "photo",
                            "updated": int(photo.stat().st_mtime), "caption_text": caption.get("text", ""),
                            "caption_italic": bool(caption.get("italic", False)), "caption_font": "Montserrat",
                            "caption_color": "#ffffff", "caption_size": 30, "caption_effect": "shadow"}
                    (suspended_payload if photo.name in suspended_names else active_payload).append(item)
                VIDEO_DIR.mkdir(parents=True, exist_ok=True)
                videos = sorted((p for p in VIDEO_DIR.iterdir() if p.is_file() and p.suffix.lower() == ".mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
                for video in videos:
                    item = {"name": video.name, "url": "/video-live/" + video.name, "type": "video", "updated": int(video.stat().st_mtime)}
                    (suspended_payload if video.name in suspended_names else active_payload).append(item)
                self.send_data(json.dumps({"photos": active_payload, "suspended": suspended_payload, "control": control}, ensure_ascii=False))
        else:
            super().do_GET()

    def do_OPTIONS(self):
        if self.path.split("?", 1)[0] not in {"/api/bookings", "/api/photos", "/api/videos", "/api/videos/chunk", "/api/show-battle-vote"}:
            self.send_error(404)
            return
        origin = self.headers.get("Origin", "")
        if origin not in BOOKING_ORIGINS or self.headers.get("Host", "").lower() not in BOOKING_HOSTS:
            self.send_error(403)
            return
        self.send_data(b"", status=204, headers={
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Vary": "Origin",
        })

    def do_POST(self):
        if self.path == "/api/show-battle-vote":
            origin = self.headers.get("Origin", "")
            if origin not in BOOKING_ORIGINS or self.headers.get("Host", "").lower() not in BOOKING_HOSTS:
                self.send_error(403)
                return
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                self.send_error(415)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 8192:
                    raise ValueError("Richiesta voto non valida.")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Richiesta voto non valida.")
                action = payload.get("action")
                voter_id = str(payload.get("voter_id", ""))
                event_id = str(payload.get("event_id", ""))
                vote_round = payload.get("vote_round")
                uuid_re = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
                if action not in {"vote_team", "vote_singer"}:
                    raise ValueError("Tipo di voto non valido.")
                # Supabase usa UUID per il votante, ma event_id è BIGINT (es. 2), non UUID.
                if not uuid_re.fullmatch(voter_id) or not re.fullmatch(r"[0-9]{1,18}", event_id):
                    raise ValueError("Identificativo voto non valido.")
                if not isinstance(vote_round, int) or isinstance(vote_round, bool) or vote_round < 1:
                    raise ValueError("Turno di votazione non valido.")
                team_id = payload.get("team_id")
                if team_id == "bianchi":
                    team = "ravenna"
                elif team_id == "blu":
                    team = "karaokisti"
                else:
                    raise ValueError("Squadra non valida.")
                singer_name = str(payload.get("singer", "")).strip()[:150]
                singer_id = str(payload.get("singer_id", "")).strip()[:80]
                if action == "vote_singer" and (not singer_id or not singer_name):
                    raise ValueError("Dati cantante mancanti.")
                target = team if action == "vote_team" else singer_id
                vote_key = f"{event_id}|{vote_round}|{voter_id}|{action}|{target}"
                with LOCK:
                    board = read_scoreboard()
                    accepted = board.setdefault("show_battle_votes", {})
                    if vote_key in accepted:
                        self.send_data(json.dumps({"ok": True, "duplicate": True, "message": "Voto già acquisito."}), headers={"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
                        return
                    accepted[vote_key] = int(time.time())
                    public_votes = board.setdefault("public_votes", {"teams": {}, "singers": {}, "events": {}, "active_round": None})
                    public_votes.setdefault("teams", {})
                    public_votes.setdefault("singers", {})
                    public_votes.setdefault("events", {})
                    for team_key in TEAM_NAMES: public_votes["teams"].setdefault(team_key, 0)
                    event_board = public_votes["events"].setdefault(event_id, {"teams": {}, "singers": {}, "rounds": {}})
                    event_board.setdefault("teams", {})
                    event_board.setdefault("singers", {})
                    event_board.setdefault("rounds", {})
                    round_key = str(vote_round)
                    round_board = event_board["rounds"].setdefault(round_key, {"teams": {}, "singers": {}, "events": []})
                    round_board.setdefault("teams", {})
                    round_board.setdefault("singers", {})
                    round_board.setdefault("events", [])
                    event = {
                        "source": "SHOW BATTLE",
                        "event_id": event_id,
                        "vote_round": vote_round,
                        "action": action,
                        "team": team,
                        "team_name": TEAM_NAMES[team],
                        "singer": singer_name if action == "vote_singer" else "",
                        "singer_id": singer_id if action == "vote_singer" else "",
                        "points": 1,
                        "timestamp": int(time.time())
                    }
                    if action == "vote_team":
                        public_votes["teams"][team] = int(public_votes["teams"].get(team, 0)) + 1
                        event_board["teams"][team] = int(event_board["teams"].get(team, 0)) + 1
                        round_board["teams"][team] = int(round_board["teams"].get(team, 0)) + 1
                    else:
                        singer_key = team + "|" + singer_id
                        for singer_bucket in (public_votes["singers"], event_board["singers"], round_board["singers"]):
                            singer_row = singer_bucket.setdefault(singer_key, {"singer_id": singer_id, "name": singer_name, "team": team, "votes": 0})
                            singer_row["name"] = singer_name
                            singer_row["votes"] = int(singer_row.get("votes", 0)) + 1
                    round_board["events"].append(event)
                    public_votes["active_round"] = {"event_id": event_id, "vote_round": vote_round}
                    # Keep the deduplication ledger bounded without removing recent rounds.
                    if len(accepted) > 50000:
                        oldest = sorted(accepted.items(), key=lambda item: item[1])[:10000]
                        for old_key, _ in oldest:
                            accepted.pop(old_key, None)
                    write_scoreboard(board)
                self.send_data(json.dumps({"ok": True, "duplicate": False, "message": "Voto ricevuto dalla REGIA."}), headers={"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                self.send_data(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), status=400, headers={"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
            except OSError:
                self.send_data('{"ok":false,"error":"Impossibile salvare il voto."}', status=500, headers={"Access-Control-Allow-Origin": origin, "Vary": "Origin"})
            return
        if self.path == "/api/scoreboard":
            if self.headers.get("Host", "").lower() not in LOCAL_HOSTS:
                self.send_error(404); return
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                self.send_error(415); return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 20000: raise ValueError("Richiesta classifica non valida.")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict): raise ValueError("Richiesta non valida.")
                with LOCK:
                    board = read_scoreboard()
                    action = payload.get("action")
                    overlay = board.setdefault("overlay", {})
                    if action == "set_result_visibility":
                        level = payload.get("level")
                        visible = payload.get("visible")
                        if level not in {"partial", "total", "singles"} or not isinstance(visible, bool):
                            raise ValueError("Comando visibilità risultati non valido.")
                        results = overlay.setdefault("results", {"partial": False, "total": False, "singles": False})
                        for result_level in ("partial", "total", "singles"): results.setdefault(result_level, False)
                        results[level] = visible
                        overlay["visible"] = any(results.values())
                        overlay["mode"] = "results" if overlay["visible"] else "hidden"
                    elif action == "assign":
                        team = payload.get("team")
                        singer = payload.get("singer", {})
                        points = payload.get("points")
                        if team not in TEAM_NAMES: raise ValueError("Seleziona una squadra valida.")
                        if not isinstance(singer, dict) or not str(singer.get("nome", "")).strip():
                            raise ValueError("Cantante non valido.")
                        if not isinstance(points, int) or points < 0:
                            raise ValueError("Punteggio non valido.")
                        name = str(singer.get("nome", "")).strip()[:150]
                        key = team + "|" + name.casefold()
                        event = {"team": team, "team_name": TEAM_NAMES[team], "singer": name,
                                 "numero": str(singer.get("numero", ""))[:20],
                                 "brano": str(singer.get("brano", ""))[:250],
                                 "points": points, "timestamp": int(time.time())}
                        board["teams"][team] = int(board["teams"].get(team, 0)) + points
                        board["singers"][key] = board["singers"].get(key, {"name": name, "team": team, "points": 0})
                        board["singers"][key]["points"] += points
                        day = board["day"]
                        day["teams"][team] = int(day["teams"].get(team, 0)) + points
                        day["singers"][key] = day["singers"].get(key, {"name": name, "team": team, "points": 0})
                        day["singers"][key]["points"] += points
                        day["events"].append(event)
                        board["history"].append(event)
                    elif action == "reset_day":
                        board["day"] = {"teams": {"ravenna": 0, "karaokisti": 0}, "singers": {}, "events": []}
                    elif action == "prepare":
                        overlay.update({"visible": True, "mode": "prepared", "reveal_step": 0})
                    elif action == "reveal":
                        overlay.update({"visible": True, "mode": "revealing", "reveal_step": 0})
                    elif action == "pause":
                        overlay["mode"] = "paused"
                    elif action == "next":
                        overlay["visible"] = True
                        overlay["reveal_step"] = min(3, int(overlay.get("reveal_step", 0)) + 1)
                        if overlay["reveal_step"] >= 3: overlay["mode"] = "winner"
                    elif action == "hide":
                        overlay.update({"visible": False, "mode": "hidden"})
                    else:
                        raise ValueError("Comando classifica non riconosciuto.")
                    write_scoreboard(board)
                self.send_data(json.dumps(board, ensure_ascii=False))
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                self.send_data(json.dumps({"error": str(exc)}, ensure_ascii=False), status=400)
            except OSError:
                self.send_data('{"error":"Impossibile salvare la classifica."}', status=500)
            return
        if self.path == "/api/photos/control":
            if self.headers.get("Host", "").lower() not in LOCAL_HOSTS:
                self.send_error(404)
                return
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                self.send_error(415)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 4096:
                    raise ValueError("Richiesta non valida")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Richiesta non valida")
                with LOCK:
                    control = read_photo_control()
                    action = payload.get("action")
                    if action == "pause":
                        control["mode"] = "paused"
                    elif action == "resume":
                        control["mode"] = "playing"
                    elif action == "stop":
                        control["mode"] = "stopped"
                        control["current"] = ""
                    elif action == "settings":
                        interval = int(payload.get("interval", control["interval"]))
                        if interval not in {3000, 5000, 7000, 10000, 15000, 20000, 30000}:
                            raise ValueError("Intervallo non valido")
                        control["interval"] = interval
                    elif action == "video_play":
                        name = payload.get("name", "")
                        if not isinstance(name, str) or name != Path(name).name or Path(name).suffix.lower() != ".mp4" or not (VIDEO_DIR / name).is_file(): raise ValueError("Video non valido o non trovato")
                        control["video_current"] = name; control["video_state"] = "playing"
                    elif action == "video_pause": control["video_state"] = "paused"
                    elif action == "video_resume":
                        if control.get("video_current"): control["video_state"] = "playing"
                    elif action in {"video_stop", "video_finished"}:
                        control["video_state"] = "stopped"; control["video_current"] = ""
                    elif action == "video_audio":
                        control["video_muted"] = bool(payload.get("muted", control.get("video_muted", False)))
                        try: control["video_volume"] = max(0.0, min(1.0, float(payload.get("volume", control.get("video_volume", 0.8)))))
                        except (TypeError, ValueError): raise ValueError("Volume non valido")
                    elif action == "caption":
                        name = payload.get("name", "")
                        text = payload.get("text", "")
                        if not isinstance(name, str) or not name or name != Path(name).name or Path(name).suffix.lower() not in {".jpg", ".png", ".webp"}:
                            raise ValueError("Nome foto non valido")
                        if not isinstance(text, str) or len(text) > 120:
                            raise ValueError("Testo non valido: massimo 120 caratteri")
                        candidate = PHOTO_DIR / name
                        if candidate.parent.resolve() != PHOTO_DIR.resolve() or not candidate.is_file():
                            self.send_data(json.dumps({"error": "La foto selezionata non esiste."}, ensure_ascii=False), status=404)
                            return
                        captions = control.setdefault("captions", {})
                        if text.strip():
                            captions[name] = {"text": text.strip(), "italic": bool(payload.get("italic", False)),
                                              "font": "Montserrat", "color": "#ffffff", "size": 30, "effect": "shadow"}
                        else:
                            captions.pop(name, None)
                    elif action == "displayed":
                        name = payload.get("name", "")
                        if not isinstance(name, str) or name != Path(name).name or Path(name).suffix.lower() not in {".jpg", ".png", ".webp"}:
                            raise ValueError("Nome foto non valido")
                        candidate = PHOTO_DIR / name
                        if name and candidate.is_file() and candidate.parent.resolve() == PHOTO_DIR.resolve():
                            control["video_current"] = ""
                            control["video_state"] = "stopped"
                            control["current"] = name
                        elif not name:
                            control["current"] = ""
                    elif action in {"suspend", "restore"}:
                        name = payload.get("name", "")
                        if not isinstance(name, str) or not name or name != Path(name).name:
                            raise ValueError("File selezionato non valido")
                        suffix = Path(name).suffix.lower()
                        if suffix == ".mp4": candidate = VIDEO_DIR / name
                        elif suffix in {".jpg", ".png", ".webp"}: candidate = PHOTO_DIR / name
                        else: raise ValueError("Tipo di file non supportato")
                        if candidate.parent.resolve() != (VIDEO_DIR if suffix == ".mp4" else PHOTO_DIR).resolve() or not candidate.is_file():
                            self.send_data(json.dumps({"error": "Il contenuto selezionato non esiste."}, ensure_ascii=False), status=404); return
                        suspended = control.setdefault("suspended", [])
                        if action == "suspend":
                            if name not in suspended: suspended.append(name)
                            if control.get("current") == name: control["current"] = ""
                            if control.get("video_current") == name:
                                control["video_current"] = ""; control["video_state"] = "stopped"
                        else:
                            control["suspended"] = [item for item in suspended if item != name]
                    elif action == "delete":
                        name = payload.get("name", "")
                        if not isinstance(name, str) or not name or name != Path(name).name:
                            raise ValueError("File da eliminare non valido")
                        suffix = Path(name).suffix.lower()
                        if suffix == ".mp4":
                            candidate = VIDEO_DIR / name
                            label = "video"
                            if candidate.parent.resolve() != VIDEO_DIR.resolve():
                                raise ValueError("Percorso video non valido")
                        elif suffix in {".jpg", ".png", ".webp"}:
                            candidate = PHOTO_DIR / name
                            label = "fotografia"
                            if candidate.parent.resolve() != PHOTO_DIR.resolve():
                                raise ValueError("Percorso fotografia non valido")
                        else:
                            raise ValueError("Tipo di file non supportato")
                        try:
                            delete_media_file(candidate, label)
                        except FileNotFoundError as exc:
                            self.send_data(json.dumps({"error": str(exc)}, ensure_ascii=False), status=404)
                            return
                        except PermissionError as exc:
                            self.send_data(json.dumps({"error": str(exc)}, ensure_ascii=False), status=403)
                            return
                        except RuntimeError as exc:
                            self.send_data(json.dumps({"error": str(exc)}, ensure_ascii=False), status=423)
                            return
                        except OSError as exc:
                            self.send_data(json.dumps({"error": str(exc)}, ensure_ascii=False), status=500)
                            return
                        control["suspended"] = [item for item in control.get("suspended", []) if item != name]
                        if control.get("video_current") == name:
                            control["video_current"] = ""
                            control["video_state"] = "stopped"
                        if control.get("current") == name:
                            control["current"] = ""
                        if suffix in {".jpg", ".png", ".webp"}:
                            control.setdefault("captions", {}).pop(name, None)
                    else:
                        raise ValueError("Comando foto non riconosciuto")
                    write_photo_control(control)
                self.send_data(json.dumps({"ok": True, "control": control}, ensure_ascii=False))
            except (ValueError, TypeError, json.JSONDecodeError):
                self.send_data('{"error":"Comando foto non valido."}', status=400)
            except OSError:
                self.send_data('{"error":"Impossibile aggiornare il controllo foto."}', status=500)
            return
        if self.path == "/api/photos":
            origin = self.headers.get("Origin", "")
            if origin not in BOOKING_ORIGINS or self.headers.get("Host", "").lower() not in BOOKING_HOSTS:
                self.send_error(403)
                return
            cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
            mime = self.headers.get("Content-Type", "").split(";")[0].lower()
            signatures = {
                "image/jpeg": lambda b: b.startswith(b"\xff\xd8\xff"),
                "image/png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
                "image/webp": lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP",
            }
            if mime not in signatures:
                self.send_data('{"error":"Formato non supportato. Usa JPG, PNG o WEBP."}', status=415, headers=cors)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 16 or length > PHOTO_MAX_BYTES:
                    raise ValueError("Ogni foto deve pesare al massimo 8 MB.")
                raw = self.rfile.read(length)
                if len(raw) != length or not signatures[mime](raw):
                    raise ValueError("Il file non è un'immagine valida.")
                client_ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
                now = time.monotonic()
                with LOCK:
                    recent = [t for t in PHOTO_UPLOAD_TIMES.get(client_ip, []) if now - t < 600]
                    if len(recent) >= 10:
                        self.send_data('{"error":"Hai raggiunto il limite temporaneo di invio. Riprova più tardi."}', status=429, headers=cors)
                        return
                    PHOTO_DIR.mkdir(parents=True, exist_ok=True)
                    suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[mime]
                    filename = f"{int(time.time())}-{uuid.uuid4().hex}{suffix}"
                    target = PHOTO_DIR / filename
                    target.write_bytes(raw)
                    recent.append(now)
                    PHOTO_UPLOAD_TIMES[client_ip] = recent
                    saved = sorted(
                        (p for p in PHOTO_DIR.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".png", ".webp"}),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True
                    )
                    for old in saved[PHOTO_MAX_COUNT:]:
                        try: old.unlink()
                        except OSError: pass
                self.send_data(json.dumps({"ok": True, "name": filename}), headers=cors)
            except ValueError as error:
                self.send_data(json.dumps({"error": str(error)}, ensure_ascii=False), status=400, headers=cors)
            except OSError:
                self.send_data('{"error":"La regia non è riuscita a salvare la fotografia."}', status=500, headers=cors)
            return
        if self.path.split("?", 1)[0] == "/api/videos/chunk":
            origin = self.headers.get("Origin", "")
            if origin not in BOOKING_ORIGINS or self.headers.get("Host", "").lower() not in BOOKING_HOSTS:
                self.send_error(403)
                return
            cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
            temp_path = None
            session_dir = None
            try:
                from urllib.parse import parse_qs, urlsplit
                query = parse_qs(urlsplit(self.path).query)
                upload_id = query.get("upload", [""])[0]
                index = int(query.get("index", ["-1"])[0])
                total_chunks = int(query.get("total", ["0"])[0])
                total_size = int(query.get("size", ["0"])[0])
                mime = query.get("mime", [""])[0].lower()
                if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
                    raise ValueError("Sessione di caricamento non valida.")
                if mime not in {"video/mp4", "video/quicktime", "application/mp4", "video/webm"}:
                    raise ValueError("Formato non supportato. Usa MP4, MOV o video compresso dal browser.")
                if total_size < 1024 or total_size > VIDEO_MAX_BYTES:
                    raise ValueError("Il video deve pesare al massimo 300 MB.")
                expected_chunks = (total_size + VIDEO_CHUNK_BYTES - 1) // VIDEO_CHUNK_BYTES
                if total_chunks != expected_chunks or index < 0 or index >= total_chunks:
                    raise ValueError("Dati del caricamento non validi.")
                content_type = self.headers.get("Content-Type", "").split(";", 1)[0].lower()
                if content_type != "application/octet-stream":
                    self.send_data('{"error":"Blocco video non valido."}', status=415, headers=cors)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                expected_length = min(VIDEO_CHUNK_BYTES, total_size - index * VIDEO_CHUNK_BYTES)
                if length != expected_length:
                    raise ValueError("Blocco incompleto o di dimensione non corretta.")
                client_ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
                now = time.monotonic()
                VIDEO_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
                session_dir = VIDEO_UPLOAD_DIR / upload_id
                with LOCK:
                    if index == 0:
                        recent = [t for t in VIDEO_UPLOAD_TIMES.get(client_ip, []) if now - t < 600]
                        if len(recent) >= 3:
                            self.send_data('{"error":"Hai raggiunto il limite temporaneo di invio video. Riprova più tardi."}', status=429, headers=cors)
                            return
                        session_dir.mkdir(parents=True, exist_ok=True)
                        metadata = {"size": total_size, "total": total_chunks, "mime": mime, "client_ip": client_ip, "created": time.time()}
                        (session_dir / "meta.json").write_text(json.dumps(metadata), encoding="utf-8")
                        recent.append(now)
                        VIDEO_UPLOAD_TIMES[client_ip] = recent
                    else:
                        meta_path = session_dir / "meta.json"
                        if not meta_path.exists():
                            raise ValueError("Sessione scaduta. Seleziona di nuovo il video.")
                        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
                        if metadata.get("size") != total_size or metadata.get("total") != total_chunks or metadata.get("mime") != mime or metadata.get("client_ip") != client_ip:
                            raise ValueError("I blocchi non appartengono allo stesso caricamento.")
                chunk_path = session_dir / (f"{index:04d}.part")
                with tempfile.NamedTemporaryFile(prefix="chunk-", suffix=".tmp", dir=str(session_dir), delete=False) as part:
                    part_path = Path(part.name)
                    remaining = length
                    while remaining:
                        data = self.rfile.read(min(1024 * 1024, remaining))
                        if not data:
                            raise ValueError("Blocco ricevuto solo parzialmente. Riprova.")
                        part.write(data)
                        remaining -= len(data)
                os.replace(part_path, chunk_path)
                if index != total_chunks - 1:
                    self.send_data(json.dumps({"ok": True, "received": index + 1, "total": total_chunks}), status=200, headers=cors)
                    return
                # The final block triggers assembly, validation and asynchronous conversion.
                missing = [n for n in range(total_chunks) if not (session_dir / f"{n:04d}.part").is_file()]
                if missing:
                    raise ValueError("Mancano alcuni blocchi del video. Riprova l'invio.")
                VIDEO_DIR.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(prefix="jh-video-assembled-", suffix=".upload", dir=str(VIDEO_DIR), delete=False) as assembled:
                    temp_path = Path(assembled.name)
                    written = 0
                    for n in range(total_chunks):
                        with (session_dir / f"{n:04d}.part").open("rb") as part:
                            while True:
                                data = part.read(1024 * 1024)
                                if not data:
                                    break
                                assembled.write(data)
                                written += len(data)
                if written != total_size:
                    raise ValueError("Il video ricomposto è incompleto. Riprova.")
                shutil.rmtree(session_dir, ignore_errors=True)
                probe_video_duration(temp_path)
                filename = f"{int(time.time())}-{uuid.uuid4().hex}.mp4"
                target = VIDEO_DIR / filename
                status_path = VIDEO_DIR / (filename + ".status.json")
                write_video_job_status(status_path, "processing", "Video ricevuto. Conversione in corso.")
                worker = threading.Thread(target=finish_video_upload, args=(temp_path, target, status_path), daemon=True)
                worker.start()
                temp_path = None
                self.send_data(json.dumps({"ok": True, "name": filename, "processing": True}), status=202, headers=cors)
            except RuntimeError as error:
                self.send_data(json.dumps({"error": str(error)}, ensure_ascii=False), status=503, headers=cors)
            except (ValueError, OSError, TypeError, json.JSONDecodeError) as error:
                if session_dir and session_dir.exists() and isinstance(error, OSError):
                    shutil.rmtree(session_dir, ignore_errors=True)
                self.send_data(json.dumps({"error": str(error) or "Caricamento video non riuscito."}, ensure_ascii=False), status=400, headers=cors)
            finally:
                if temp_path and temp_path.exists():
                    try: temp_path.unlink()
                    except OSError: pass
            return
        if self.path == "/api/videos":
            origin = self.headers.get("Origin", "")
            if origin not in BOOKING_ORIGINS or self.headers.get("Host", "").lower() not in BOOKING_HOSTS:
                self.send_error(403)
                return
            cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
            mime = self.headers.get("Content-Type", "").split(";")[0].lower()
            if mime not in {"video/mp4", "video/quicktime", "application/mp4", "video/webm"}:
                self.send_data('{"error":"Formato non supportato. Usa MP4, MOV o video compresso dal browser."}', status=415, headers=cors)
                return
            temp_path = None
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1024 or length > VIDEO_MAX_BYTES:
                    raise ValueError("Il video deve pesare al massimo 300 MB.")
                client_ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
                now = time.monotonic()
                with LOCK:
                    recent = [t for t in VIDEO_UPLOAD_TIMES.get(client_ip, []) if now - t < 600]
                    if len(recent) >= 3:
                        self.send_data('{"error":"Hai raggiunto il limite temporaneo di invio video. Riprova più tardi."}', status=429, headers=cors)
                        return
                VIDEO_DIR.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(prefix="jh-video-", suffix=".upload", dir=str(VIDEO_DIR), delete=False) as temp:
                    remaining = length
                    while remaining:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise ValueError("Upload incompleto. Riprova.")
                        temp.write(chunk)
                        remaining -= len(chunk)
                    temp_path = Path(temp.name)
                probe_video_duration(temp_path)
                filename = f"{int(time.time())}-{uuid.uuid4().hex}.mp4"
                target = VIDEO_DIR / filename
                status_path = VIDEO_DIR / (filename + ".status.json")
                write_video_job_status(status_path, "processing", "Video ricevuto. Conversione in corso.")
                worker = threading.Thread(target=finish_video_upload, args=(temp_path, target, status_path), daemon=True)
                worker.start()
                temp_path = None  # il file temporaneo ora appartiene al worker
                with LOCK:
                    recent = [t for t in VIDEO_UPLOAD_TIMES.get(client_ip, []) if now - t < 600]
                    recent.append(now)
                    VIDEO_UPLOAD_TIMES[client_ip] = recent
                self.send_data(json.dumps({"ok": True, "name": filename, "processing": True}), status=202, headers=cors)
            except RuntimeError as error:
                self.send_data(json.dumps({"error": str(error)}, ensure_ascii=False), status=503, headers=cors)
            except ValueError as error:
                self.send_data(json.dumps({"error": str(error)}, ensure_ascii=False), status=400, headers=cors)
            except OSError:
                self.send_data('{"error":"La regia non è riuscita a ricevere il video."}', status=500, headers=cors)
            finally:
                if temp_path and temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
            return
        if self.path == "/api/show-battle-vote":
            origin = self.headers.get("Origin", "")
            if origin not in BOOKING_ORIGINS or self.headers.get("Host", "").lower() not in BOOKING_HOSTS:
                self.send_error(403)
                return
            cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                self.send_data('{"ok":false,"error":"Tipo di richiesta non valido."}', status=415, headers=cors)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 4096:
                    raise ValueError("Richiesta non valida.")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Richiesta non valida.")
                action = payload.get("action")
                voter_id = str(payload.get("voter_id", ""))
                event_id = str(payload.get("event_id", ""))
                vote_round = payload.get("vote_round")
                if not re.fullmatch(r"[0-9a-fA-F-]{36}", voter_id) or not re.fullmatch(r"[0-9a-fA-F-]{36}", event_id):
                    raise ValueError("Identificativo voto non valido.")
                if not isinstance(vote_round, int) or vote_round < 1:
                    raise ValueError("Turno di votazione non valido.")
                if action not in {"vote_team", "vote_singer"}:
                    raise ValueError("Tipo di voto non valido.")
                team_id = str(payload.get("team_id", ""))
                team = {"bianchi": "ravenna", "blu": "karaokisti"}.get(team_id)
                singer_id = str(payload.get("singer_id", ""))
                singer_name = str(payload.get("singer", "")).strip()[:150]
                if action == "vote_team" and team is None:
                    raise ValueError("Squadra non valida.")
                if action == "vote_singer" and (not singer_id or not singer_name or team is None):
                    raise ValueError("Dati cantante non validi.")
                vote_key = f"{event_id}|{vote_round}|{voter_id}|{action}|{team_id if action == 'vote_team' else singer_id}"
                with LOCK:
                    board = read_scoreboard()
                    processed = board.setdefault("public_vote_keys", [])
                    if vote_key in processed:
                        self.send_data(json.dumps({"ok": True, "duplicate": True}, ensure_ascii=False), headers=cors)
                        return
                    if action == "vote_team":
                        board["teams"][team] = int(board["teams"].get(team, 0)) + 1
                        board["day"]["teams"][team] = int(board["day"]["teams"].get(team, 0)) + 1
                        event = {"source":"public_vote","kind":"team","team":team,"team_name":TEAM_NAMES[team],"singer":"","points":1,"event_id":event_id,"vote_round":vote_round,"timestamp":int(time.time())}
                    else:
                        key = team + "|" + singer_name.casefold()
                        singer = board["singers"].setdefault(key, {"name":singer_name,"team":team,"points":0})
                        singer["points"] = int(singer.get("points",0)) + 1
                        day_singer = board["day"]["singers"].setdefault(key, {"name":singer_name,"team":team,"points":0})
                        day_singer["points"] = int(day_singer.get("points",0)) + 1
                        board["teams"][team] = int(board["teams"].get(team, 0)) + 1
                        board["day"]["teams"][team] = int(board["day"]["teams"].get(team, 0)) + 1
                        event = {"source":"public_vote","kind":"singer","team":team,"team_name":TEAM_NAMES[team],"singer":singer_name,"singer_id":singer_id,"points":1,"event_id":event_id,"vote_round":vote_round,"timestamp":int(time.time())}
                    board["day"]["events"].append(event)
                    board["history"].append(event)
                    processed.append(vote_key)
                    if len(processed) > 20000:
                        del processed[:-20000]
                    write_scoreboard(board)
                self.send_data('{"ok":true}', headers=cors)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                self.send_data(json.dumps({"ok":False,"error":str(exc)}, ensure_ascii=False), status=400, headers=cors)
            except OSError:
                self.send_data('{"ok":false,"error":"Impossibile aggiornare la classifica REGIA."}', status=500, headers=cors)
            return
        if self.path == "/api/bookings":
            origin = self.headers.get("Origin", "")
            if origin not in BOOKING_ORIGINS or self.headers.get("Host", "").lower() not in BOOKING_HOSTS:
                self.send_error(403)
                return
            cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                self.send_data('{"error":"Tipo di richiesta non valido."}', status=415, headers=cors)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 8192:
                    raise ValueError("Richiesta non valida.")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Richiesta non valida.")
                if str(payload.get("website", "")).strip():
                    self.send_data('{"ok":true}', headers=cors)
                    return
                def clean(key, maximum, required=False):
                    value = payload.get(key, "")
                    if not isinstance(value, str):
                        raise ValueError("Controlla i campi inseriti.")
                    value = unicodedata.normalize("NFC", value).strip()
                    if len(value) > maximum or (required and not value):
                        raise ValueError("Controlla i campi inseriti.")
                    if any(ord(char) < 32 and char not in "\t\n\r" for char in value):
                        raise ValueError("Controlla i campi inseriti.")
                    return value
                nome = clean("nome", 80, True).upper()
                brano = clean("brano", 160, True)
                dedica = clean("dedica", 240)
                client_ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
                now = time.monotonic()
                with LOCK:
                    recent = [t for t in BOOKING_TIMES.get(client_ip, []) if now - t < 60]
                    if len(recent) >= 5:
                        self.send_data('{"error":"Hai inviato troppe richieste. Riprova tra un minuto."}', status=429, headers=cors)
                        return
                    state = read_state()
                    if len(state.get("prossimi", [])) >= 200:
                        self.send_data('{"error":"La coda è piena. Avvisa la regia."}', status=409, headers=cors)
                        return
                    numbers = [int(p.get("numero", "0")) for p in [state.get("palco", {}), *state.get("prossimi", [])] if str(p.get("numero", "0")).isdigit()]
                    numero = str(max(numbers, default=0) + 1).zfill(2)
                    person = {"numero": numero, "nome": nome, "brano": brano}
                    if dedica:
                        person["dedica"] = dedica
                    state.setdefault("prossimi", []).append(person)
                    temp = STORE.with_suffix(".tmp")
                    temp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
                    os.replace(temp, STORE)
                    recent.append(now)
                    BOOKING_TIMES[client_ip] = recent
                self.send_data(json.dumps({"ok": True, "numero": numero}), headers=cors)
            except (ValueError, KeyError, TypeError, json.JSONDecodeError):
                self.send_data('{"error":"Controlla nome e canzone e riprova."}', status=400, headers=cors)
            except OSError:
                self.send_data('{"error":"La regia non è riuscita a salvare la prenotazione."}', status=500, headers=cors)
            return
        if self.headers.get("Host", "").lower() not in LOCAL_HOSTS:
            self.send_error(404)
            return
        if self.path != "/api/state":
            self.send_error(404)
            return
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            self.send_error(415)
            return
        origin = self.headers.get("Origin")
        if origin and origin != "http://127.0.0.1:18791":
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 1000000:
                raise ValueError("Dimensione non valida")
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("prossimi"), list):
                raise ValueError("Coda non valida")
            nova = data.setdefault("nova", json.loads(json.dumps(NOVA_DEFAULT)))
            if not isinstance(nova, dict):
                raise ValueError("Comando Nova non valido")
            if nova.get("action", "seduta") not in {"seduta", "alzati", "cammina", "cambiarsi"}:
                raise ValueError("Azione Nova non valida")
            if nova.get("outfit", "sport") not in {"sport", "casa"}:
                raise ValueError("Abbigliamento Nova non valido")
            nova["message"] = str(nova.get("message", NOVA_DEFAULT["message"]))[:160]
            for person in [data["palco"], *data["prossimi"]]:
                if not isinstance(person, dict):
                    raise ValueError("Cantante non valido")
                if not all(isinstance(person.get(k), str) for k in ("numero","nome","brano")):
                    raise ValueError("Campi non validi")
            with LOCK:
                temp = STORE.with_suffix(".tmp")
                temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(temp, STORE)
            self.send_data('{"ok":true}')
        except (ValueError, KeyError, TypeError):
            self.send_error(400)
        except OSError:
            self.send_error(500)

    def log_message(self, *args):
        pass

ThreadingHTTPServer(("127.0.0.1", 18791), Handler).serve_forever()