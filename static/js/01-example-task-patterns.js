/* ------------------------------------------------- example task patterns */
/* Clickable chips under the task box. Each is a short, natural task starter
   a regular person would actually type — but every one still carries the
   three things a good brief needs (a where, a report-back, and one fence),
   so the coach lights up green when one is loaded. */
const EXAMPLE_TASKS = [
  {
    cat: "School",
    label: "check assignments",
    text: "Check my school portal for assignments that are due soon and tell me which ones I haven't submitted yet. Don't submit anything — just report.",
  },
  {
    cat: "School",
    label: "get handouts",
    text: "Download this week's files from my course page into my Downloads folder and tell me the filenames. If something needs a login I haven't done, ask me first.",
  },
  {
    cat: "Shopping",
    label: "find a deal",
    text: "Search eBay for a used ThinkPad T480 under $50 and give me a shortlist of the best three with prices and links. Research only — don't buy or contact anyone.",
  },
  {
    cat: "Shopping",
    label: "price check",
    text: "Look up recent sold prices for a used NES console on eBay and tell me the last five prices with dates. Don't list anything or change my account.",
  },
  {
    cat: "Accounts",
    label: "subscription audit",
    text: "Check whether I have any active paid subscriptions on <site> and report the plan, price, and renewal date. Don't cancel or change anything.",
  },
  {
    cat: "Accounts",
    label: "new account",
    text: "Help me create an account on <site>. Ask me for each detail instead of guessing, and pause if a CAPTCHA or verification code shows up.",
  },
];
