# Create the server and put the platform live

Do the steps in order. **Send back** says what to report to Claude after a step. Never send a key, a
password, `.env` or the `.pem` file to anyone, including Claude.

In the commands, replace `NAME` with the full server name from step 4, for example
`tomato-ai-platform.centralindia.cloudapp.azure.com`.

Read on 22 December 2026. The button names come from Microsoft's documentation, not from a logged-in
portal, so a label may differ slightly. Points marked (unchecked) are listed again at the end.

**Before you start:** `main` on GitHub must contain this `deploy/` folder, because the server downloads
the code from there.

## 1. How much credit is left?

Azure for Students has no budget alerts: the **Budgets** entry is missing from the subscription's menu, and
Microsoft lists this offer (`MS-AZR-0170P`) as not supported. So look yourself, now and every few days:

1. Open [portal.azure.com](https://portal.azure.com), search for **Subscriptions** and open **Azure for
   Students**.
2. Click the yellow line **To check your remaining credit**.

**Never click** **Upgrade** on that page. It turns the account into one that can charge real money. Leave
**Upgrade coverage** alone too: it switches on a security service that costs money.

**Good to know:** the real stop is the credit. When all 100 USD are used, Azure switches everything off, and
with no card on the account there is nothing to pay. Our own limit is 50 USD, and the server needs about 22
until 15 January.

**Send back:** the credit that is left, and the date it ends.

## 2. Which regions may you use?

A student account may be limited to a few regions, and they differ from student to student.

1. Search for **Policy**, then open **Authoring**, **Assignments**, with the scope **Azure for Students**.
2. If the list is empty, there is no rule to see: take **Central India**.
3. If it has **Allowed resource deployment regions**, open it and read the list under **Parameters**. Take the
   first of these that is on it: **Central India**, **South India**, **Southeast Asia**, **UAE North**, or
   else the one nearest to India.

**Send back:** your choice.

## 3. Create the server

Search for **Virtual machines**, then **Create**, **Virtual machine**. Leave everything alone that this
table does not mention.

| Tab | Field | Value |
| --- | --- | --- |
| Basics | Resource group | **Create new**: `tomato` |
| | Virtual machine name | `tomato-ai` |
| | Region | from step 2 |
| | Availability options | **No infrastructure redundancy required** |
| | Image | **Ubuntu Server 24.04 LTS**, x64, Gen2 |
| | Run with Azure Spot discount | off. Azure may switch such a server off at any time |
| | Size | **See all sizes**, then **Standard_B2als_v2** |
| | Authentication type, Username | **SSH public key**, `azureuser` |
| | SSH public key source, Key pair name | **Generate new key pair**, `tomato-ai_key` |
| | Select inbound ports | **SSH (22)**, **HTTP (80)** and **HTTPS (443)** |
| Disks | OS disk size, type | **Image default (30 GiB)**, **Premium SSD** |
| Networking | Public IP | the new one it suggests |
| | Load balancing | **None** |
| Management | Auto-shutdown | **off**. It would switch the server off every evening |
| | Backup | off |
| Monitoring | Alert rules | off |

If the size is not offered, try `Standard_B2ls_v2`, then `Standard_B2s`, then the next region from step 2.
All three have 2 processors and 4 GB. Do not take a size with a `p` after the number, such as
`B2pls_v2`: it has an Arm processor, which this project is not tested on.

Then **Review + create**. Check that the price is below 0.07 USD an hour, then **Create**, then
**Download private key and create resource**. The key can be downloaded only this once.

**You should see** "Your deployment is complete".

**Send back:** the size, the region and the price per hour it showed.

## 4. A name for it, and a closed door for SSH

1. **Go to resource**. In the overview, next to **DNS name**, select **Not configured**. Enter a label such
   as `tomato-ai-platform`, then **Save**. Back in the overview, copy the full **DNS name**.
2. In the left menu open **Networking**, then **Network settings**. Open the rule for port **22** and change
   **Source** from **Any** to **My IP address**. **Save**. Leave 80 and 443 open to everyone.

If your internet provider gives you a new address later, SSH stops answering. Repeat point 2 then; the
website is not affected.

**Send back:** the DNS name.

## 5. First login

In PowerShell on your computer:

```powershell
New-Item -ItemType Directory -Force "$HOME\.ssh"; Move-Item "$HOME\Downloads\tomato-ai_key.pem" "$HOME\.ssh\"
```

```powershell
ssh -i "$HOME\.ssh\tomato-ai_key.pem" azureuser@NAME
```

Answer `yes` to the question about the unknown host; it comes only the first time.

**You should see** a line that ends in `azureuser@tomato-ai:~$`. The commands in steps 6 and 7 go there.

## 6. Prepare the server

```bash
sudo apt-get update && sudo apt-get install -y git
```

```bash
git clone https://github.com/Binitpyro/tomato-ai-platform.git && cd tomato-ai-platform && sudo bash deploy/setup-vm.sh
```

**You should see** a last line that says "Now log out and in again". Type `exit`, then log in again with the
`ssh` command from step 5. Without this, Docker refuses to talk to you.

## 7. Settings, then go live

```bash
cd ~/tomato-ai-platform && cp .env.example .env && nano .env
```

Fill in these lines. In nano a right click pastes.

| Line | Value |
| --- | --- |
| `GROQ_API_KEY` | your Groq key |
| `GEMINI_API_KEY` | your Gemini key |
| `CLOUDFLARE_API_KEY` | optional: your Cloudflare Workers AI key |
| `CLOUDFLARE_BASE_URL` | only with the Cloudflare key: remove the `# ` in front and replace `<account-id>` |
| `SITE_ADDRESS` | near the end: remove the `# ` in front and enter `NAME`, without `https://` |

**Leave `NVIDIA_API_KEY`, `OPENROUTER_API_KEY` and `LOCAL_API_KEY` empty.** They are for your laptop only:
NVIDIA's trial terms do not allow a service for other people. `deploy.sh` refuses to start when one of them
has a value. Leave the passwords empty as well; the next command makes them.

Save with Ctrl+O and Enter, leave with Ctrl+X. Then:

```bash
bash deploy/deploy.sh
```

It asks whether to write random values for the four empty passwords: answer `y`. The first time it downloads
and builds everything, so expect 5 to 15 minutes. Later runs take one or two.

**You should see** "LIVE:" with the version and the address at the end.

**Send back:** the last five lines of that output.

Then, for your own password manager only: `grep ADMIN_PASSWORD .env` shows the admin password.

## 8. Check it from your own computer

```powershell
curl.exe https://NAME/healthz
```

**You should see** `{"service":"gateway","status":"ok"}`. Then check that the database and Redis are closed
to the world:

```powershell
Test-NetConnection NAME -Port 5432; Test-NetConnection NAME -Port 6379
```

**You should see** `TcpTestSucceeded : False` twice. Last, type `sudo reboot` on the server, wait three
minutes and repeat the first command. The platform must be back without your help.

**Send back:** the three results.

## 9. An outside check

Needs the file `.github/workflows/uptime.yml` on `main`. On GitHub open the repository, **Settings**,
**Secrets and variables**, **Actions**, tab **Variables**, **New repository variable**: name `SITE_URL`,
value `https://NAME`. Then open **Actions**, **Uptime**, **Run workflow**, and look for a green tick.

It only asks the health addresses. It never sends a chat request, because one every 5 minutes would use up
Groq's free limit of 100 a day. GitHub emails you when a run fails. It is free for a public repository, but
"every 5 minutes" is a wish: GitHub drops most of these runs. On 23 December 2026 it ran four times in 21 hours.
To hear of an outage within minutes, a free UptimeRobot account checks `https://NAME/healthz` every 5 minutes
(set up and tested on 24 December 2026). Use a **Keyword** monitor that alerts when `"status":"ok"` does not exist.
The normal HTTP monitor sends `HEAD` on the free plan, and the services answer that with 405 even when all is well.

## Later: new versions, and going back

Log in, then:

```bash
cd ~/tomato-ai-platform && bash deploy/deploy.sh
```

It takes the newest `main`. While it builds, the old version keeps answering; only the change-over itself
takes the site away, for about 10 seconds. At the end it prints the command for going back, which is the
same script with the old version's number. The data stays when you go back, and so do database changes.
That is safe as long as new migrations only add things.

## When something fails

| You see | Do this |
| --- | --- |
| "disallowed by Azure" or "disallowed by policy" | The region is not on your list from step 2. Take another one |
| The size is grey, "not available" or `SkuNotAvailable` | Take the next size, then the next region |
| "exceeding approved cores quota" | Look at **Subscriptions**, **Usage + quotas**, and send it back |
| `ssh`: connection timed out | Your address changed. Repeat step 4, point 2 |
| `ssh`: "UNPROTECTED PRIVATE KEY FILE" | `icacls "$HOME\.ssh\tomato-ai_key.pem" /inheritance:r /grant:r "${env:USERNAME}:R"` |
| "Docker does not answer" | Log out and in again after step 6 |
| "The build failed" | Run it again: mostly a download broke off. The old version is still running |
| "Not every service became healthy" | The lines above it name the service and the reason. Send them back |
| "password authentication failed for user tomato" | `POSTGRES_PASSWORD` was changed after the database was made. Put the old value back |
| "does not answer", and Caddy's errors mention `rateLimited` | See [the certificate](#the-https-certificate) |
| Everything is slow | In the portal open **Metrics**, **CPU Credits Remaining**. At zero the server runs at its base speed; it recovers by itself |

## After the results

- **Delete everything:** search for **Resource groups**, open `tomato`, **Delete resource group**, type its
  name. Server, disk, address and all data are gone for good, and it costs nothing any more.
- **Pause:** **Stop** on the server's page in the portal, until it says "Stopped (deallocated)". Disk and
  address still cost about 0.30 USD a day. `sudo shutdown` on the server is not enough: Azure keeps charging.

## What it costs

Read from [Microsoft's public price list](https://prices.azure.com/api/retail/prices) on 22 December 2026, in
USD without tax, for 25 full days (22 December to 15 January, 600 hours) in Central India:

| | Price | Until 15 January |
| --- | --- | ---: |
| Server `Standard_B2als_v2` | 0.0246 an hour | 14.76 |
| Disk, Premium SSD 32 GB (P4) | 5.28 a month | 4.34 |
| Public address, Standard | 0.005 an hour | 3.00 |
| Outgoing traffic | first 100 GB a month free, then 0.12 per GB | 0.00 |
| **Total** | **0.88 a day** | **22.10** |

**It stays under 50 USD**, and would reach it in the middle of February. Other choices until 15 January:

| | `B2als_v2` | `B2ls_v2` | `B2s` |
| --- | ---: | ---: | ---: |
| Central India | 22.10 | 34.22 | 34.22 |
| UAE North | 34.79 | 37.85 | 37.67 |
| Southeast Asia | 35.66 | 39.02 | 39.02 |
| South India | 38.71 | 42.13 | 41.71 |

What would push it over 50 USD: a size with more than 4 GB outside Central India, a second server, Backup or
Defender plans, more than about 200 GB of traffic a month, or forgetting to delete it.

## The HTTPS certificate

Caddy fetches a free certificate from Let's Encrypt by itself and renews it. One risk is not in our hands:
Let's Encrypt allows a limited number of new certificates per week for each registered domain. The names
under `cloudapp.azure.com` are [not on the Public Suffix List](https://publicsuffix.org/list/public_suffix_list.dat)
(checked on 22 December), so all Azure customers share the limit of `azure.com`. Let's Encrypt
[confirmed in 2024](https://community.letsencrypt.org/t/hitting-rate-limit-for-swedencentral-cloudapp-azure-com/217855)
that `azure.com` has a higher limit than normal, but not how high.

If it is used up, `deploy.sh` ends with "does not answer" and Caddy's log says `rateLimited`. Caddy keeps
trying by itself for up to 30 days, but with longer and longer breaks. To make it try at once, wait an hour
and run `docker compose restart caddy`. Do not delete the volume `tomato_caddy_data`: it holds the
certificate, and only five new ones a week are given for the same name.

## Sources, and what is unchecked

[Create a Linux VM](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/quick-create-portal) ·
[DNS name](https://learn.microsoft.com/en-us/azure/virtual-machines/create-fqdn) ·
[Offers without cost tools](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/understand-cost-mgt-data) ·
[Azure for Students](https://learn.microsoft.com/en-us/azure/education-hub/about-azure-for-students) ·
[Firewall rules](https://learn.microsoft.com/en-us/azure/virtual-network/manage-network-security-group) ·
[Stopped or deallocated](https://learn.microsoft.com/en-us/azure/virtual-machines/states-billing) ·
[B2als_v2](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/basv2-series) ·
[Retiring sizes](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/lifecycle/retirements-and-capacity-restrictions) ·
[Let's Encrypt limits](https://letsencrypt.org/docs/rate-limits/) ·
[GitHub schedules](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

- `B2s` was the first plan. Microsoft retires it in 2028 and restricts it for new subscriptions, so it is
  now the last choice. `B2als_v2` is newer, costs 45% less in Central India and may use more processor
  time before it is slowed down (30% instead of 20%).
- (unchecked) Which regions and sizes your own account may use. The way to find the region list comes from
  [an answer in Microsoft's forum](https://learn.microsoft.com/en-us/answers/questions/6045737/azure-for-students-vm-deployment-blocked-by-confli),
  not from the documentation.
- (unchecked) Whether tax is taken from the student credit. With 18% on top, the total would be 26 USD.
