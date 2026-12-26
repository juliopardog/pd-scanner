# Team profiles

Like IAM on AWS, for the scanner.

- **Julio is root.** He signs in with the dashboard password, as before, and leaves the
  username empty. He isn't a profile, so nobody can change, limit or remove him.
- **Only Julio manages the team**: Settings > Team, or `python -m scanner team ...` on the laptop.
- **New profiles start as viewers** (least privilege). Julio picks the role:
  - `viewer`: reads only
  - `member`: works the way the bots do; a status change becomes a proposal for Julio
  - `admin`: everything Julio can do on contracts, but not the team list
- **Every change is logged** under the person's own name in the audit log.
- **Profiles can't delete anything.**
- **Passwords are set on the laptop only**, never through the app or chat:
  `python -m scanner team set-password USERNAME`. A new password signs that person out.
- **Turning a profile off** signs them out at once. **Removing** it is for good; the name
  stays in the log so old entries still say who did what.
- A profile with a Pardo address can have drafts (`for_person`). The 4 AM drop fills only
  the mailbox the scanner's Google sign-in belongs to, so another person's drafts wait.

Laptop commands:
```
python -m scanner team list
python -m scanner team create sam --name "Sam Smith" --email sam@pardodigital.com --role viewer
python -m scanner team set-password sam
python -m scanner team role sam --role member
python -m scanner team disable sam
python -m scanner team enable sam
python -m scanner team remove sam
```
