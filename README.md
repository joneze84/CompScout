<p align="center"><img src="compscout.png" width="110" alt=""></p>
<h1 align="center">CompScout</h1>
<p align="center"><b>Get the best chance for your money on UK prize competitions.</b><br>A free Windows app that checks over 100 sites, works out the real odds and shows you where your next few pounds go furthest.</p>
<p align="center">
<a href="https://github.com/joneze84/CompScout/releases/latest/download/CompScout.zip"><b>⬇️ Download CompScout</b></a> &nbsp;·&nbsp;
<a href="#installing-it">How to install</a> &nbsp;·&nbsp;
<a href="GUIDE.md">How to use it</a> &nbsp;·&nbsp;
<a href="#is-it-safe">Is it safe?</a> &nbsp;·&nbsp;
<a href="https://buymeacoffee.com/compscout">☕ Buy me a coffee</a>
</p>

> **Fully independent.** CompScout is not advertising. No competition site pays for it, sponsors it or has any say in what it shows, and none of its links earn anything. It isn't connected to or endorsed by any site it lists.
>
> **Safe to try.** All the code is public on this page. There's no sign-up, it never asks for a password, and nothing you enter is sent to me. VirusTotal ran the download past 66 virus checkers and [none of them flagged it](https://www.virustotal.com/gui/file/e5e965e4a6cf1b8bf2b9ce15151674789944021d61ad7253fcb992ff096ff286).
>
> **The goal.** I'd love to put CompScout online, so it works on your phone with nothing to install. Every [coffee](https://buymeacoffee.com/compscout) goes towards the hosting.

![The Deals page, with the competitions that come out best on the figures](screenshots/deals.jpg)

## What it does

Most competition sites show you a big prize and a small ticket price. They don't make it easy to see which comps actually give you a decent chance. CompScout reads the live figures from over 100 UK sites, does the maths and puts the best ones in front of you.

- 🔥 **Hot deals.** The comps with standout odds right now, glowing so you can't miss them, with the reasons in plain English.
- 🙋 **Help me choose.** Say what you'd like to win, how much you'd spend and how soon. It shows the comps that fit best, and how many tickets your money buys in each.
- 💷 **Budget planner.** Say you have £20 to spend. It spreads it across the comps that give you the best chance, tells you how many tickets to buy in each, and works out your overall chance of winning something.
- 🎯 **Real odds.** For example, "10 tickets at £1: 1 in 85 (1.2%) for the main prize, 1 in 12 (8.3%) for an instant win". It shows the odds on the tickets sold so far, and the likely odds by the close.
- 👥 **Who else is in?** On sites that show their entry list, press one button to see who has the most tickets, how many people are in and where you come.
- 🗓️ **See when it draws.** Every comp shows its draw date and time as the site gives them, and how long is left. Your own next draw stays in the side panel.
- 🔄 **Have my odds changed?** Press **Check my odds** on anything you've entered. It reads the comp again, usually in about ten seconds, and shows your chance now next to what it was when you entered.
- 📈 **Learns each site's late rush.** Some sites sell a third of their tickets in the last hour, others hardly any. CompScout learns which from the draws it sees finish, so the likely odds by the close get closer the longer you use it.
- 🏆 **Did I win?** Mark a comp as entered and CompScout looks up the result after the draw. It shows who won and, where the site's list allows, how many tickets they had. Add your name or ticket numbers and it alerts you if the winner looks like you.
- 🔍 **Find a prize.** Want an iPhone, a camper van or a set of golf clubs? Search every site at once and see who has it, at what price and at what odds. Save a search and it tells you when a new one appears.
- ⏰ **Last-minute bargains.** Some draws close half empty. Watch one and CompScout checks it every few minutes in its last hour, then sounds an alert before it closes.
- 🎁 **Free entries.** Every free comp in one list, taken one after another so it only needs a few clicks each. You still enter each one yourself.
- 🏪 **Every site on its own page.** All its current comps with odds, and how many tickets come out as sensible on the figures.
- 📊 **Your own record.** Log what you buy and win to see what you've really spent, what came back, and how your luck compares.
- 📈 **Analytics.** Which prizes give the most back per £1, and which sites' draws usually end up emptiest.
- 🧭 **It keeps growing.** It can look for new sites and check their draw rules for you, or you can type in one you know.

**Only sites that say their draws go ahead however many tickets sell.** Sites that can extend the closing date, cancel or shrink the prize because of slow sales are left out. You can read each site's promise inside the app.

| Help me choose | Spread a budget |
|---|---|
| ![A few questions, then the competitions that fit best](screenshots/choose.jpg) | ![The Budget page with a suggested mix of tickets](screenshots/budget.jpg) |
| **Find a prize** | **Every site** |
| ![Searching for a prize across every site](screenshots/find.jpg) | ![One site's current competitions](screenshots/sites.jpg) |

![Who else is in: everyone in one draw, with you at the top](screenshots/who.jpg)

*Who else is in? The names in this picture are made up.*

![The Analytics page, with charts comparing odds and prices](screenshots/analytics.jpg)

## Installing it

You need **Windows 10 or 11** and about **2 GB of free space**. The first setup takes a few minutes, and after that it opens from an icon on your desktop.

1. **[Download CompScout](https://github.com/joneze84/CompScout/releases/latest/download/CompScout.zip).** It arrives as a zip file.
2. **Unzip it.** Right-click the file and choose **Extract All**. Put the folder somewhere it can stay, such as Documents, because the desktop icon points to it.
3. **Open the folder and double-click `start_app`.** (Windows may show it as `start_app.bat`.)
4. **If it asks to install Python, press Y.** Python is the free language CompScout is written in. If you already have it, you won't be asked.
5. **Wait for it to open.** From then on, use the **CompScout** icon on your desktop.

The first check of every site takes around ten minutes, and competitions appear as each one is read. **[How to use CompScout](GUIDE.md)** walks you through it from there, and the same guide is on the **Help** page in the app.

**"Windows protected your PC"?** You may see this blue box the first time, because CompScout is a free project without a paid publisher certificate. If you're happy to go ahead, click **More info**, then **Run anyway**. If you'd rather not, that's completely fine.

<details>
<summary><b>On a Mac</b></summary>

There's a `start_app.command` file for Macs, but it hasn't been tested on one. If macOS won't open it, open Terminal, type `bash ` with a space after it, drag the file into the window and press Return.
</details>

<details>
<summary><b>If something goes wrong</b></summary>

- **It says it's still inside its zip file.** Go back to step 2 and choose Extract All.
- **Setup stops part way.** Check your internet connection and double-click `start_app` again. It carries on from where it stopped.
- **The desktop icon stopped working.** The folder was probably moved. Double-click `start_app` in its new place to make a new icon.
- **A site shows no competitions.** Sites change their pages now and then. Tell me on the [Issues page](https://github.com/joneze84/CompScout/issues) and I'll take a look.
</details>

## Is it safe?

You should ask that about anything you download, so here's exactly what it does.

**It doesn't:**
- ask for any account, password or card details
- log in to competition sites, buy tickets or enter anything for you
- send your entries, spending or searches to me or anyone else. There is no CompScout server, and I can't see who uses it or how
- show adverts or track you. The only thing that pops up is a coffee reminder from me: when you open the app each day, once more later that day, and when you log a win. One click closes it, and the thank-you code supporters get turns it off

**It does:**
- run entirely on your own PC, and only your PC can open it
- keep your entries and settings, including the name you use on each site if you choose to give it, in a folder called `.compscout` in your user folder. You can move it in Settings. A daily backup is saved inside the CompScout folder
- read public competition pages using its own hidden copy of the Chrome browser (Google's version for testing), much as you would by visiting them. It goes slowly, follows each site's published rules for automated visitors, and never tries to get round a site's bot checks
- read a competition's public entry list when you ask it to, and shortly before the draw for ones you've entered. It keeps the names of the 20 biggest entrants, only on your PC, and deletes them once the draw is over
- look up the results of competitions you've marked as entered, on the sites' own pages
- show competition pictures straight from the sites, so they see an ordinary visit from your internet connection
- use a web search and public lists when you press the button to look for new sites
- download Python (if you need it), a handful of well-known free packages and that hidden browser from their official sources during setup

**About virus checkers:** the version 1.2.2 download was scanned on VirusTotal on 30 December 2026, and none of its 66 checkers flagged it ([see the result](https://www.virustotal.com/gui/file/e5e965e4a6cf1b8bf2b9ce15151674789944021d61ad7253fcb992ff096ff286)). A hidden browser visiting lots of sites is unusual, so a security program may occasionally block an address or ask about it. CompScout works fine if you leave that address blocked, so you never need to allow one.

**You don't have to take my word for it.** Every line of the code is on this page, in plain text. If you know someone technical, ask them to have a look.

**To remove it completely,** delete the CompScout folder, the desktop icon and the `.compscout` folder in your user folder.

## Good to know

- **The figures come from the sites' own pages.** They can change by the minute, and a page can occasionally be misread. Always check the competition's page before you buy.
- **A draw promise is what a site says it will do.** CompScout reads and quotes it, but can't guarantee any site keeps its word.
- **It's gambling-like spending.** Most tickets lose money on average, so only spend what you're happy to lose. You must be 18 or over to enter these competitions. Free, confidential help is available from [GambleAware](https://www.gambleaware.org) or on 0808 8020 133.
- **Run a site listed here?** If something about your site is wrong, or you'd rather not be included, open an [issue](https://github.com/joneze84/CompScout/issues) and I'll sort it out.

## Found a bug or got an idea?

Tell me on the [Issues page](https://github.com/joneze84/CompScout/issues), or use the **Report a bug or suggest an idea** button in the app under Settings. You need a free GitHub account, and what you write is public, so leave out anything personal.

## Updating

Download the zip again and unzip it over your old folder, replacing the files. Your entries and settings are kept separately, so they stay. Any sites you added yourself will need adding again.

## ☕ Buy me a coffee

CompScout is free, with nothing locked away. If it has saved you some time or helped you find a good comp, you can [buy me a coffee](https://buymeacoffee.com/compscout). It helps me keep it updated, and it's completely optional. The thank-you message includes a code that turns off the coffee reminders in the app.

<img src="screenshots/coffee-qr.png" width="170" alt="QR code that opens the Buy Me a Coffee page">

*On your phone? Scan this to open the page.*

**What I'd love to do next:** put CompScout online, so it works on your phone with nothing to install. Hosting that properly costs money every month, so every coffee goes towards making it happen. It's a goal rather than a promise, and this version stays free either way.

## Licence

Free to use, change and share for anything non-commercial, under the [PolyForm Noncommercial licence](LICENSE). You may not sell it.

Site names, competition titles and prize pictures belong to their owners and are shown only so you can find the original competition.
