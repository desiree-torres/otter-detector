import { useEffect, useState } from "react";
import { supabase } from "./supabase";
import Auth from "./Auth";

// Session gate shared by the labeler and /water: signed out -> Auth,
// signed in -> children (remounted if a different user signs in).
export default function SessionGate({ children }) {
  const [session, setSession] = useState(undefined); // undefined = still checking
  const [recovering, setRecovering] = useState(false);

  useEffect(() => {
    supabase.auth.getSession().then(({ data }) => setSession(data.session));
    const { data: sub } = supabase.auth.onAuthStateChange((event, s) => {
      if (event === "PASSWORD_RECOVERY") setRecovering(true);
      setSession(s);
    });
    return () => sub.subscription.unsubscribe();
  }, []);

  if (session === undefined) return <p className="loading">Loading…</p>;
  if (recovering) return <Auth initialMode="reset" onDone={() => setRecovering(false)} />;
  if (!session) return <Auth />;
  return <div key={session.user.id} style={{ display: "contents" }}>{children}</div>;
}
