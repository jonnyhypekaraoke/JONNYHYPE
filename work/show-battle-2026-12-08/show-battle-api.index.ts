import { createClient } from "npm:@supabase/supabase-js@2";

const corsHeaders = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, apikey, content-type, x-client-info",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Vary": "Origin",
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { ...corsHeaders, "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });

const url = Deno.env.get("SUPABASE_URL")!;
const anonKey = Deno.env.get("SUPABASE_ANON_KEY")!;
const serviceKey = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!;
const service = createClient(url, serviceKey, { auth: { persistSession: false, autoRefreshToken: false } });

async function hashIp(ip: string) {
  const bytes = new TextEncoder().encode(ip);
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest)).map(x => x.toString(16).padStart(2, "0")).join("");
}

Deno.serve(async (req: Request) => {
  const origin = req.headers.get("origin") ?? "";
  if (origin && origin !== "https://jonnyhype.it" && origin !== "https://www.jonnyhype.it" && !origin.startsWith("http://localhost")) {
    return json({ ok: false, message: "Origine non autorizzata." }, 403);
  }
  if (req.method === "OPTIONS") return new Response("ok", { headers: corsHeaders });

  if (req.method === "GET") {
    const requestedVoter = new URL(req.url).searchParams.get("voter_id") ?? "";
    const voterId = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(requestedVoter) ? requestedVoter : null;
    const { data, error } = await service.rpc("sb_public_state", { p_voter_id: voterId });
    if (error) return json({ ok: false, message: "Impossibile leggere la votazione." }, 500);
    const pairRound = Number(data?.vote_round ?? 0) + (data?.is_open ? 0 : 1);
    const { data: pair, error: pairError } = await service.rpc("sb_get_round_pair", {
      p_event_id: data?.event?.id, p_vote_round: pairRound,
    });
    if (pairError) return json({ ok: false, message: "Impossibile leggere la coppia della manche." }, 500);
    const pairIds = pair ? [pair.singer_one_id, pair.singer_two_id] : [];
    const safeState = {
      ...data,
      round_pair: pair ? { singer_one_id: pair.singer_one_id, singer_two_id: pair.singer_two_id, vote_round: pair.vote_round } : null,
      teams: (data?.teams ?? []).map(({ votes, total_votes, vote_count, ...team }: Record<string, unknown>) => team),
      singers: (data?.singers ?? [])
        .filter((singer: Record<string, unknown>) => pairIds.includes(String(singer.id)))
        .map(({ votes, total_votes, vote_count, ...singer }: Record<string, unknown>) => singer),
    };
    return json({ ok: true, state: safeState });
  }

  if (req.method !== "POST") return json({ ok: false, message: "Metodo non supportato." }, 405);

  let body: Record<string, unknown>;
  try { body = await req.json(); } catch { return json({ ok: false, message: "Richiesta non valida." }, 400); }

  const action = String(body.action ?? "");

  if (action === "vote_team" || action === "vote_singer") {
    const voterId = String(body.voter_id ?? "");
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(voterId)) {
      return json({ ok: false, message: "Identificativo voto non valido." }, 400);
    }
    const ip = req.headers.get("cf-connecting-ip") ?? req.headers.get("x-forwarded-for")?.split(",")[0].trim() ?? "unknown";
    const ipHash = await hashIp(ip);
    const { data: allowed, error: limitError } = await service.rpc("sb_allow_vote_request", { p_ip_hash: ipHash });
    if (limitError || allowed !== true) return json({ ok: false, message: "Hai effettuato troppe richieste. Riprova tra qualche minuto." }, 429);

    if (action === "vote_singer") {
      const singerId = String(body.singer_id ?? "");
      const { data: control, error: controlError } = await service.from("sb_control").select("is_open,vote_round").eq("id", 1).single();
      if (controlError || !control?.is_open) return json({ ok: false, message: "Le votazioni sono chiuse." }, 409);
      const { data: activeEvent, error: eventError } = await service.from("sb_events").select("event_id").eq("status", "active").order("event_number", { ascending: false }).limit(1).maybeSingle();
      if (eventError || !activeEvent) return json({ ok: false, message: "Nessuna serata attiva." }, 409);
      const { data: pair, error: pairError } = await service.rpc("sb_get_round_pair", {
        p_event_id: activeEvent.event_id, p_vote_round: control.vote_round,
      });
      if (pairError || !pair || ![pair.singer_one_id, pair.singer_two_id].includes(singerId)) {
        return json({ ok: false, message: "Puoi votare soltanto i due cantanti selezionati per questa manche." }, 409);
      }
    }
    const params = action === "vote_team"
      ? { p_voter_id: voterId, p_team_id: String(body.team_id ?? "") }
      : { p_voter_id: voterId, p_singer_id: String(body.singer_id ?? "") };
    const { data, error } = action === "vote_team"
      ? await service.rpc("sb_cast_team_vote", params)
      : await service.rpc("sb_cast_singer_vote", params);
    if (error) return json({ ok: false, message: "Non è stato possibile registrare il voto." }, 500);
    return json(data, data?.ok ? 200 : 409);
  }

  // Secret-link admin authentication. The URL fragment is exchanged for a 12-hour session.
  const hashText = async (value: string) => {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
    return Array.from(new Uint8Array(digest)).map(x => x.toString(16).padStart(2, "0")).join("");
  };

  if (action === "admin_link_login") {
    const secret = String(body.secret ?? "");
    if (!/^[A-Za-z0-9_-]{50,100}$/.test(secret)) return json({ ok: false, message: "Link non valido o revocato." }, 401);
    const secretHash = await hashText(secret);
    const bytes = crypto.getRandomValues(new Uint8Array(32));
    const token = Array.from(bytes).map(x => x.toString(16).padStart(2, "0")).join("");
    const tokenHash = await hashText(token);
    const { data, error } = await service.rpc("sb_admin_link_login", {
      p_secret_hash: secretHash, p_token_hash: tokenHash,
    });
    if (error) return json({ ok: false, message: "Servizio di accesso temporaneamente non disponibile." }, 500);
    if (!data?.ok) return json(data ?? { ok: false, message: "Link non valido o revocato." }, 401);
    return json({ ok: true, token, expires_in: data.expires_in });
  }

  const token = String(body.token ?? "");
  if (action === "admin_session_check") {
    if (!/^[0-9a-f]{64}$/.test(token)) return json({ ok: false }, 401);
    const tokenHash = await hashText(token);
    const { data: valid, error } = await service.rpc("sb_admin_session_valid", { p_token_hash: tokenHash });
    if (error || valid !== true) return json({ ok: false }, 401);
    return json({ ok: true });
  }
  if (!/^[0-9a-f]{64}$/.test(token)) return json({ ok: false, message: "Sessione non valida. Riapri il collegamento privato." }, 401);
  const tokenHash = await hashText(token);

  if (action === "admin_get_state") {
    const { data: valid, error: ve } = await service.rpc("sb_admin_session_valid", { p_token_hash: tokenHash });
    if (ve || valid !== true) return json({ ok: false, message: "Sessione scaduta. Riapri il link riservato." }, 401);
    const { data, error } = await service.rpc("sb_public_state", { p_voter_id: null });
    if (error) return json({ ok: false, message: "Impossibile leggere i risultati." }, 500);
    const pairRound = Number(data?.vote_round ?? 0) + (data?.is_open ? 0 : 1);
    const { data: pair, error: pairError } = await service.rpc("sb_get_round_pair", {
      p_event_id: data?.event?.id, p_vote_round: pairRound,
    });
    if (pairError) return json({ ok: false, message: "Impossibile leggere la coppia della manche." }, 500);
    return json({ ok: true, state: { ...data, round_pair: pair ? { singer_one_id: pair.singer_one_id, singer_two_id: pair.singer_two_id, vote_round: pair.vote_round } : null, round_pair_round: pairRound } });
  }

  if (action === "admin_set_round_pair") {
    const { data: valid, error: ve } = await service.rpc("sb_admin_session_valid", { p_token_hash: tokenHash });
    if (ve || valid !== true) return json({ ok: false, message: "Sessione scaduta. Riapri il link riservato." }, 401);
    const singerOne = String(body.singer_one_id ?? "").trim();
    const singerTwo = String(body.singer_two_id ?? "").trim();
    if (!/^[A-Za-z0-9_-]{1,80}$/.test(singerOne) || !/^[A-Za-z0-9_-]{1,80}$/.test(singerTwo) || singerOne === singerTwo) {
      return json({ ok: false, message: "Seleziona esattamente due cantanti diversi." }, 400);
    }
    const { data: control, error: controlError } = await service.from("sb_control").select("is_open,vote_round").eq("id", 1).single();
    if (controlError || !control || control.is_open) return json({ ok: false, message: "Chiudi le votazioni prima di cambiare la coppia della prossima manche." }, 409);
    const { data: current, error: eventError } = await service.from("sb_events").select("event_id,event_number").eq("status", "active").order("event_number", { ascending: false }).limit(1).maybeSingle();
    if (eventError || !current) return json({ ok: false, message: "Non c'è una serata attiva." }, 409);
    const { data: singers, error: singerError } = await service.from("sb_singers").select("singer_id").in("singer_id", [singerOne, singerTwo]);
    if (singerError || (singers?.length ?? 0) !== 2) return json({ ok: false, message: "Uno o entrambi i cantanti non esistono." }, 400);
    const nextRound = Number(control.vote_round) + 1;
    const { data: savedPair, error: saveError } = await service.rpc("sb_admin_set_round_pair", {
      p_event_id: current.event_id, p_vote_round: nextRound,
      p_singer_one_id: singerOne, p_singer_two_id: singerTwo,
    });
    if (saveError || !savedPair?.ok) return json({ ok: false, message: savedPair?.message || "Salvataggio coppia non riuscito." }, 500);
    return json({ ok: true, message: "Coppia salvata per la prossima manche.", event_number: current.event_number, vote_round: nextRound, singer_one_id: singerOne, singer_two_id: singerTwo });
  }

  if (action === "admin_close_event") {
    const { data: valid, error: ve } = await service.rpc("sb_admin_session_valid", { p_token_hash: tokenHash });
    if (ve || valid !== true) return json({ ok: false, message: "Sessione scaduta. Riapri il link riservato." }, 401);
    const { data: current, error: readError } = await service.from("sb_events").select("event_id,event_number,status").eq("status","active").order("event_number",{ascending:false}).limit(1).maybeSingle();
    if (readError || !current) return json({ ok:false, message:"Non c'è una serata attiva da chiudere." },409);
    const { error: closeError } = await service.from("sb_events").update({status:"completed",closed_at:new Date().toISOString()}).eq("event_id",current.event_id);
    if (closeError) return json({ok:false,message:"Chiusura serata non riuscita."},500);
    const { error: controlError } = await service.from("sb_control").update({is_open:false,updated_at:new Date().toISOString()}).eq("id",1);
    if (controlError) return json({ok:false,message:"Serata archiviata, ma non è stato possibile aggiornare lo stato votazioni."},500);
    return json({ok:true,message:"Serata chiusa e archiviata. I voti restano nella classifica generale.",event_number:current.event_number});
  }

  if (action === "admin_new_event") {
    const { data: valid, error: ve } = await service.rpc("sb_admin_session_valid", { p_token_hash: tokenHash });
    if (ve || valid !== true) return json({ ok: false, message: "Sessione scaduta. Riapri il link riservato." }, 401);
    const { data: active } = await service.from("sb_events").select("event_id").eq("status","active").limit(1).maybeSingle();
    if (active) return json({ok:false,message:"Prima chiudi e archivia la serata attuale."},409);
    const { data: latest, error: latestError } = await service.from("sb_events").select("event_number").order("event_number",{ascending:false}).limit(1).maybeSingle();
    if (latestError) return json({ok:false,message:"Impossibile leggere lo storico delle serate."},500);
    const nextNumber = (latest?.event_number ?? 0) + 1;
    const d = new Date();
    const label = "SERATA " + nextNumber + " – " + d.toLocaleDateString("it-IT",{day:"2-digit",month:"long",year:"numeric"}).toUpperCase();
    const { data: created, error: createError } = await service.from("sb_events").insert({event_number:nextNumber,event_label:label,event_date:d.toISOString().slice(0,10),status:"active"}).select("event_id,event_number,event_label").single();
    if (createError) return json({ok:false,message:"Creazione nuova serata non riuscita: "+createError.message},500);
    const { error: controlError } = await service.from("sb_control").update({is_open:false,updated_at:new Date().toISOString()}).eq("id",1);
    if (controlError) return json({ok:false,message:"Serata creata ma non è stato possibile mantenere chiuse le votazioni."},500);
    return json({ok:true,message:"Serata "+nextNumber+" creata. Classifiche serata a zero; classifica generale conservata.",event:created});
  }

  if (action === "admin_pin_set_open") {
    if (body.open === true) {
      const { data: control, error: controlError } = await service.from("sb_control").select("is_open,vote_round").eq("id", 1).single();
      const { data: activeEvent, error: eventError } = await service.from("sb_events").select("event_id").eq("status", "active").order("event_number", { ascending: false }).limit(1).maybeSingle();
      if (controlError || eventError || !control || !activeEvent) return json({ ok: false, message: "Nessuna serata attiva disponibile." }, 409);
      const targetRound = Number(control.vote_round) + (control.is_open ? 0 : 1);
      const { data: pair, error: pairError } = await service.rpc("sb_get_round_pair", {
        p_event_id: activeEvent.event_id, p_vote_round: targetRound,
      });
      if (pairError || !pair?.singer_one_id || !pair?.singer_two_id || pair.singer_one_id === pair.singer_two_id) {
        return json({ ok: false, message: "Prima seleziona e salva esattamente due cantanti per la prossima manche." }, 409);
      }
    }
    const { data, error } = await service.rpc("sb_admin_pin_set_open", { p_token_hash: tokenHash, p_open: body.open === true });
    if (error) return json({ ok: false, message: "Non è stato possibile aggiornare lo stato." }, 500);
    return json(data, data?.ok ? 200 : 403);
  }

  if (action === "admin_clear_current_event_votes" || action === "admin_delete_all_vote_history") {
    const { data: sessionValid, error: sessionError } = await service.rpc("sb_admin_session_valid", { p_token_hash: tokenHash });
    if (sessionError || sessionValid !== true) return json({ ok: false, message: "Sessione scaduta. Riapri il link riservato." }, 401);
    let teamDelete = service.from("sb_team_votes").delete().not("event_id", "is", null).select("voter_id");
    let singerDelete = service.from("sb_singer_votes").delete().not("event_id", "is", null).select("voter_id");
    let scopeMessage = "";
    if (action === "admin_clear_current_event_votes") {
      const { data: current, error: eventError } = await service.from("sb_events").select("event_id,event_number").eq("status", "active").order("event_number", { ascending: false }).limit(1).maybeSingle();
      if (eventError || !current) return json({ ok: false, message: "Non c'è una serata attiva: nessun voto è stato modificato." }, 409);
      teamDelete = service.from("sb_team_votes").delete().eq("event_id", current.event_id).select("voter_id");
      singerDelete = service.from("sb_singer_votes").delete().eq("event_id", current.event_id).select("voter_id");
      scopeMessage = "serata " + current.event_number;
    } else {
      scopeMessage = "tutto lo storico di tutte le serate";
    }
    const { data: removedTeams, error: teamError } = await teamDelete;
    if (teamError) return json({ ok: false, message: "Errore durante l'eliminazione dei voti squadra: " + teamError.message }, 500);
    const { data: removedSingers, error: singerError } = await singerDelete;
    if (singerError) return json({ ok: false, message: "Voti squadra eliminati (" + (removedTeams?.length ?? 0) + "), ma errore sui voti cantanti: " + singerError.message }, 500);
    return json({ ok: true, removed_team_votes: removedTeams?.length ?? 0, removed_singer_votes: removedSingers?.length ?? 0, message: "Eliminati definitivamente " + (removedTeams?.length ?? 0) + " voti squadra e " + (removedSingers?.length ?? 0) + " voti cantanti da " + scopeMessage + "." });
  }

  if (action === "admin_clear_singer_votes") {
    const { data: sessionValid, error: sessionError } = await service.rpc("sb_admin_session_valid", { p_token_hash: tokenHash });
    if (sessionError || sessionValid !== true) return json({ ok: false, message: "Sessione scaduta. Riapri il link riservato." }, 401);
    const singerId = String(body.singer_id ?? "");
    if (!/^[a-zA-Z0-9_-]{1,80}$/.test(singerId)) return json({ ok: false, message: "Cantante non valido." }, 400);
    const { data: current, error: eventError } = await service.from("sb_events").select("event_id,event_number").eq("status", "active").order("event_number", { ascending: false }).limit(1).maybeSingle();
    if (eventError || !current) return json({ ok: false, message: "Non c'è una serata attiva: nessun voto è stato modificato." }, 409);
    const { data: control, error: controlError } = await service.from("sb_control").select("vote_round").eq("id", 1).single();
    if (controlError || !control) return json({ ok: false, message: "Impossibile leggere il turno di voto: nessun voto è stato modificato." }, 500);
    const { data: removed, error: deleteError } = await service.from("sb_singer_votes").delete().eq("event_id", current.event_id).eq("vote_round", control.vote_round).eq("singer_id", singerId).select("voter_id");
    if (deleteError) return json({ ok: false, message: "Impossibile annullare i voti: " + deleteError.message }, 500);
    const count = removed?.length ?? 0;
    return json({ ok: true, removed_count: count, event_number: current.event_number, message: count ? "Annullati " + count + " voti per questo cantante nel turno attuale della serata " + current.event_number + ". Gli spettatori potranno votarlo nuovamente." : "Questo cantante non ha voti registrati nel turno attuale." });
  }

  if (action === "admin_upload_photo") {
    const { data: sessionValid, error: sessionError } = await service.rpc("sb_admin_session_valid", { p_token_hash: tokenHash });
    if (sessionError || sessionValid !== true) return json({ ok: false, message: "Sessione scaduta. Riapri il link riservato." }, 401);
    const singerId = String(body.singer_id ?? "");
    const imageData = String(body.image_data ?? "");
    const match = imageData.match(/^data:image\/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)$/);
    if (!/^[a-zA-Z0-9_-]{1,80}$/.test(singerId) || !match) {
      return json({ ok: false, message: "Immagine non valida. Usa JPG, PNG o WebP." }, 400);
    }
    const raw = atob(match[2]);
    if (raw.length > 1800000) return json({ ok: false, message: "La foto è troppo grande. Riprova con un'immagine più leggera." }, 413);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
    const ext = match[1] === "jpeg" ? "jpg" : match[1];
    const path = singerId + "-" + crypto.randomUUID() + "." + ext;
    const { error: bucketError } = await service.storage.createBucket("show-battle-photos", { public: true, fileSizeLimit: 2000000, allowedMimeTypes: ["image/jpeg", "image/png", "image/webp"] });
    if (bucketError && !String(bucketError.message ?? "").toLowerCase().includes("already")) {
      const { data: existing } = await service.storage.getBucket("show-battle-photos");
      if (!existing) return json({ ok: false, message: "Archivio foto non disponibile: " + bucketError.message }, 500);
    }
    const contentType = "image/" + match[1];
    const { error: uploadError } = await service.storage.from("show-battle-photos").upload(path, bytes, { contentType, upsert: false, cacheControl: "31536000" });
    if (uploadError) return json({ ok: false, message: "Caricamento non riuscito: " + uploadError.message }, 500);
    const { data: publicData } = service.storage.from("show-battle-photos").getPublicUrl(path);
    return json({ ok: true, photo_url: publicData.publicUrl });
  }

  if (action === "admin_reset_votes") {
    return json({ ok: false, message: "L'azzeramento dei voti è stato disattivato: usa CHIUDI E ARCHIVIA SERATA e poi CREA NUOVA SERATA. Lo storico non viene cancellato." }, 410);
  }

  if (action === "admin_delete_singer") {
    const { data: sessionValid, error: sessionError } = await service.rpc("sb_admin_session_valid", { p_token_hash: tokenHash });
    if (sessionError || sessionValid !== true) return json({ ok: false, message: "Sessione scaduta. Riapri il link riservato." }, 401);
    const singerId = String(body.singer_id ?? "");
    if (!/^[a-zA-Z0-9_-]{1,80}$/.test(singerId)) return json({ ok: false, message: "Scheda non valida." }, 400);
    const { data: singer, error: readError } = await service.from("sb_singers").select("sort_order").eq("singer_id", singerId).maybeSingle();
    if (readError || !singer) return json({ ok: false, message: "Scheda non trovata." }, 404);
    const { count, error: countError } = await service.from("sb_singer_votes").select("*", { count: "exact", head: true }).eq("singer_id", singerId);
    if (countError) return json({ ok: false, message: "Impossibile verificare i voti: operazione annullata." }, 500);
    if ((count ?? 0) > 0) return json({ ok: false, message: "Questa scheda ha già ricevuto voti. Per proteggere la classifica non può essere svuotata." }, 409);
    const { error: resetError } = await service.from("sb_singers").update({ display_name: "CANTANTE " + singer.sort_order, photo_url: null, updated_at: new Date().toISOString() }).eq("singer_id", singerId);
    if (resetError) return json({ ok: false, message: "Impossibile svuotare la scheda: " + resetError.message }, 500);
    return json({ ok: true, message: "Contenuti eliminati. La scheda è rimasta disponibile." });
  }

  if (action === "admin_pin_update_singer") {
    const { data, error } = await service.rpc("sb_admin_pin_update_singer", {
      p_token_hash: tokenHash,
      p_singer_id: String(body.singer_id ?? ""),
      p_name: String(body.name ?? ""),
      p_photo_url: body.photo_url ? String(body.photo_url) : null,
    });
    if (error) return json({ ok: false, message: "Non è stato possibile aggiornare la scheda." }, 500);
    return json(data, data?.ok ? 200 : 403);
  }

  return json({ ok: false, message: "Azione sconosciuta." }, 400);
});
