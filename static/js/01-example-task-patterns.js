/* ------------------------------------------------- example task patterns */
/* Clickable chips under the task box. Each is a best-practice brief:
   site + concrete goal + output format + explicit off-limits. The
   "stop and ask instead of guessing" clause matters: it gives the agent a
   safe exit when a page doesn't match, instead of improvising. */
const EXAMPLE_TASKS = [
  {
    cat: "school",
    label: "assignment check",
    text: "Log into my school portal, open the assignments page, and list every assignment with its due date and whether it's submitted. If the login page or portal looks different than expected, stop and ask me instead of guessing.",
  },
  {
    cat: "school",
    label: "download handouts",
    text: "Go to my school portal's course page and download this week's syllabus and any posted handouts into my Downloads folder. Tell me the exact filenames you saved. If a file needs a login or verification I haven't done, ask me and wait.",
  },
  {
    cat: "ebay",
    label: "deal hunt",
    text: "Search eBay for a used ThinkPad T480 under $50 with at least 8GB RAM. Compare the first two pages of listings and give me a ranked shortlist: item title, price, shipping cost, condition, seller rating, and the listing URL. Do not buy anything, watch anything, or contact any seller — research only.",
  },
  {
    cat: "ebay",
    label: "sold-price check",
    text: "On eBay, search for “NES console” and then filter to Sold listings. Report the 5 most recent sold prices with their dates so I know what mine is worth. Do not list anything or change any of my account settings.",
  },
  {
    cat: "accounts",
    label: "trial audit",
    text: "Log into <site> and check whether I have an active paid subscription or free trial. Report the plan, renewal date, and price. Do not cancel, change payment methods, or edit any settings — just report. If you can't find the subscription page, ask me.",
  },
  {
    cat: "accounts",
    label: "supervised signup",
    text: "Walk me through creating an account on <site>. Fill in only the fields I type in chat and confirm each form with me before submitting. If a CAPTCHA, email/SMS code, or phone verification appears, stop and let me handle it. Never invent answers about me.",
  },
];
