**Done in #44, #47, #48, #49, #50, #53, #57 and #66.** The two screenshots were never in git.

- fix formatting, add uploaded timestamp to pending so i know when were those uploaded ![evidence](./image.png)
  → refined: [bugs/inqueue-markdown-italics.md](../bugs/inqueue-markdown-italics.md), [features/inqueue-redesign.md](../features/inqueue-redesign.md)
- petition retry queue is not working and it should ask for the project before showring the missing token message so it has all the detaila needed to reetry after the token is updated ![evidence](./image-1.png)
  → refined: [bugs/petition-queue-missing-project-context.md](../bugs/petition-queue-missing-project-context.md)
- agregar al daily polling que se pueda especificar el project de claude con el yt channel, asi por ejemplo tengo esos para investments pero tmbn dr la rosa para exercise, etc.
  → refined: [features/per-channel-project-and-baseline-seed.md](../features/per-channel-project-and-baseline-seed.md)
- tmbn estaria bueno un weekly recap el sunday asi corro los transcript analysis y tengo visibilidad de que videos se transcribieron en la semana
  → refined: [features/weekly-recap.md](../features/weekly-recap.md)
- add a /version command that prints the git commit hash and the date of the last commit, so we can know which version is running in production
  → refined: [features/version-command.md](../features/version-command.md)
- add /subscribed command to show the channels we are subscribed to for the auto upload. same with a /subscribe command to add a new channel, maybe using an url to a video of the channel
  → refined: [features/subscribe-commands.md](../features/subscribe-commands.md)
- remove channels.json from git: it's deployment data (personal channels + Claude project UUIDs), writable at runtime like the other gitignored state files. Ship channels.example.json, gitignore the real one, build the image with an empty file, and mount a host copy on the VPS (like cookies.txt) with a `deploy.sh channels` sync — also fixes /subscribe edits being wiped on every redeploy
  → refined: [features/channels-json-out-of-git.md](../features/channels-json-out-of-git.md)
