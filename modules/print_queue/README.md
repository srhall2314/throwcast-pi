# print_queue

Prints PDFs, pictures and plain text on an ordinary paper printer on the home network, through the owner's AI.

- **No CUPS, no driver.** `ipp.py` speaks IPP to the printer; `mdns.py` finds it (AirPrint).
- **Only printers we've printed on.** `supported.json` lists them by the model they report. To add one: print text, a PDF, a photo and both sides on it, try paper out and cancel, then add its line. `send` is `pdf`, or left out for pictures of the pages (PWG or Apple raster).
- **Nobody's file reaches the printer as it came.** The sandbox (throwaway user, no network) makes a new PDF of it: `pages.py` for pictures and text, then Ghostscript.
- **Never twice.** A job that broke off while going out is looked up on the printer, by its id in the job's name. If it isn't there, it's `uncertain`, and a person looks.
- **Page limit.** More pages than `page_limit` (20 to start, pages times copies) waits for a person's yes.
- **Settings page:** three rows only, because Pi 0.23.1's page runs over with more and its Back stops working. Paper, color and two-sided are set by the owner's AI (`print_queue.settings`). They can go on the page once Pis have the fix from birds 0.8.0.
- **Kept:** each job's name, pages and result, for the last 50. The pages themselves go when the job ends.
- **Not encrypted** when the printer has no IPPS (the Canon MF731C hasn't): the page then crosses the home network as it is.

Tests: `python3 -m unittest discover -s modules/print_queue/test`. The ones that make real pages need `ghostscript`, `python3-pil` and `fonts-dejavu-core`.
