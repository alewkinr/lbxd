---
worth: later
where: src/lbxd/letterboxd/client.py:111
added: 2026-12-23
---
# read search results beyond Letterboxd's first page

`lbxd search` sends one request and cuts that results page to the requested size. When the caller asks for
more movies than the page holds, it gets only what is there and an empty `next_page_token`, although
Letterboxd may have more.

Read the following results pages when more movies are asked for, and return a token while Letterboxd has
another results page. Callers then need no change.

To check first: how the site addresses later results pages and marks the last one. The search fixture needs
a capture that shows it. Each further page is one more paced request. A better query, for example with the
year, often finds the movie without this. Raised in the review of PR #5.
