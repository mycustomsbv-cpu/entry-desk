// Entry Desk: where the page reads its data from.
// Both values are safe to publish: the publishable key can only READ the
// public tariff tables, enforced by Row Level Security in the database.
// NEVER put the secret key (sb_secret_...) here.
//
// Find them in Supabase: Project Settings > API Keys (publishable key)
// and Project Settings > Data API (project URL).
window.ENTRY_DESK_CONFIG = {
  supabaseUrl: "https://bwpmvdhvwgshvazlkbce.supabase.co",
  publishableKey: "sb_publishable_XxZg27g1rY3qX7By5l0ZWA_emFpLSJp"
};
