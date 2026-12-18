# Search & Download

## Settings

By default, work directory will be the directory where `insarhub-app` is run, user may
specify the work directory under setting

<!-- screenshot: settings panel open -->
![Settings Panel](fig/settings_light.png#only-light){: .doc-img}
![Settings Panel](fig/settings_dark.png#only-dark){: .doc-img}
/// caption
Settings panel showing work directory and API configuration.
///

### Checking your credentials

The **Auth** tab lists each account InSARHub uses, with a status on the right of its row. Open the tab, or click **Refresh**, to run the checks again. While a check runs the row shows **Checking…**: the NASA Earthdata check takes around 6–10 seconds, and each HyP3 account (the main account and every account in the credit pool) can take longer, so the rows fill in one by one.

The credit-pool accounts are checked in parallel. The **HyP3 (NASA ASF)** main row is different: it logs in with the same `~/.netrc` Earthdata entry, so it waits until the Earthdata row has answered and appears later (about 20 seconds on real servers).

The Earthdata Login row makes a real, read-only login with the username and password from `~/.netrc`. It does not just look for the entry, and it never creates a token. The statuses are:

| Status | Meaning |
|--------|---------|
| ✓ Connected | Earthdata Login accepted the credentials |
| Service unavailable (amber) | Earthdata could not be reached or answered with a server error (HTTP 5xx or 429); the credentials were not judged |
| Invalid credentials | Earthdata rejected the username or password in `~/.netrc` |
| Not configured | There is no complete `machine urs.earthdata.nasa.gov` entry in `~/.netrc` |
| Error | The check failed in some other way |

The **HyP3 (NASA ASF)** row and each **HyP3 Credit Pool** account show a credit count when they work, and otherwise one of **Service unavailable** (amber), **Wrong password**, **Not configured** or **Error**. Only the Earthdata row ever shows **Invalid credentials**. The CDSE and CDS rows only show Connected or Not connected.

If Earthdata rejects the `~/.netrc` password, the Earthdata row shows **Invalid credentials** and the HyP3 (NASA ASF) row shows **Wrong password**, with details saying its login was not attempted. HyP3 uses the same Earthdata credentials, so a second login would only fail again.

A username or password that contains characters HTTP basic auth cannot send (anything outside Latin-1, such as Chinese characters) is reported as such, and no login is tried: the Earthdata row shows **Invalid credentials**, HyP3 rows show **Wrong password**, and the details say why. Change the password to use Latin-1 characters only. Error details never include the password text.

Hover over a status, or tab to its **?** button and press Enter or click it, to read the reason for it. Press **Esc** to close the box.

**Outage or credentials?** Amber means the service did not answer properly, so nothing is known about your credentials: wait and press **Refresh**. **Invalid credentials** and **Wrong password** mean the service answered and refused the login: fix `~/.netrc` (or the pool entry). When every HyP3 account reports **Service unavailable** with the same reason, the panel shows one banner above the credit pool:

> The login service is unavailable: *reason*. This is a service-side outage, not a problem with your credentials. Try again later.

A check that gets no answer for 30 seconds is given up on and shown as unavailable, with the detail "No response from ... within 30 s; try again later." The HyP3 main check starts only after Earthdata has answered, so if both services stall the panel can take up to 60 seconds before it finishes. If many checks have timed out in a row, new ones are not started and the detail reads, for example, "The HyP3 login was not started: 64 earlier account checks are still waiting for an answer; try again later, or restart the GUI server if this persists." In that case restart `insarhub-app`.

---

## Searching for Scenes

1. Select a downloader
2. Draw an AOI on the map
3. Set the date range (default is `S1_SLC`)
3. Click **Search**

<!-- screenshot: search panel with results -->
![Search Panel](fig/search_light.gif#only-light){: .doc-img}
![Search Panel](fig/search_dark.gif#only-dark){: .doc-img}
/// caption
Search panel showing available Sentinel-1 stacks.
///

Search results appear as footprints overlaid on the map. Click any footprint to open the **Scene Detail** panel, which displays acquisition metadata including platform, orbit, beam mode, polarization, file size, and download options for that scene.

Click **▸ View Detail** in the Scene Detail panel to expand the job drawer showing the full list of individual scenes in the stack. Click **◂ Hide Detail** to collapse it.

Check sigle or multiple footprints in the stack panel, click `+Add Job` to create a process directory.

<!-- screenshot: search results footprints on map -->
![Search Results](fig/search_results_light.png#only-light){: .doc-img style="width: 100%"}
![Search Results](fig/search_results_dark.png#only-dark){: .doc-img style="width: 100%"}
/// caption
Search result footprints displayed on the map. Click a footprint to view scene details.
///


---

## Searching by Granule Names

To fetch specific scenes instead of searching an area, click **Filters** in the top bar and use **Granule Names** (marked "overrides date/spatial search"). While names are loaded, the AOI and date range are ignored.

There are two ways to enter names:

- Click **↑ Upload File** and choose a `.csv`, `.xlsx` or `.txt` file. The names it holds are listed in the box below.
- Type or paste names into the box, one per line or separated by commas or spaces. The placeholder is an example scene name for the selected downloader (for example, a Sentinel-1 SLC scene name when `S1_SLC` is selected), so you can see the shape of name that downloader expects.

Hover over the **?** beside the file type list, tab to it, or click it to see the accepted formats. Press **Esc** to close it. An upload is always read by the server, not in the browser, so a file gets the same result here as with the CLI. The rules are:

- Text, and every CSV or Excel cell, is split on whitespace and commas, so names can be on separate lines, separated by spaces, or comma-separated.
- Surrounding quotes are stripped.
- A token that starts with `#` is skipped.
- One extension such as `.zip`, `.SAFE` or `.h5` is stripped from each name.
- Only name-like tokens are kept: at least 20 characters of letters, digits, `_` and `-`.
- Duplicates are removed.

If a file has no valid names, the panel shows the server's reason ("No valid scene names found"). A count of loaded scenes appears under the box, and **Clear** empties it.

---

## Downloading

After adding job into the work directory, click `Jobs` on the top panel, a job folder should present with the downloader tag. Click the tag will lead you to download options.

<!-- screenshot: search results footprints on map -->
![New Job](fig/new_job_light.gif#only-light){: .doc-img style="width: 100%"}
![New Job](fig/new_job_dark.gif#only-dark){: .doc-img style="width: 100%"}
/// caption
Add a new job to the work directory
///


For a full description of all downloader parameters and options, see the [Downloader Reference](../advanced/downloader.md).

### Downloading Orbit Files

Click **Download Orbit Files** to download the corresponding precise orbit files for the stack. Orbit files are required for accurate InSAR processing and will be saved alongside the scene data in the work directory.

## Selecting Pairs

Constructing a well-designed interferometric pair network is a critical step in time-series InSAR analysis. 

In your job panel, click **Edit Network** to open the interactive baseline–time graph editor.

![Edit Network](fig/processor_edit_network_light.gif#only-light){: .doc-img style="width: 100%"}
![Edit Network](fig/processor_edit_network_dark.gif#only-dark){: .doc-img style="width: 100%"}
/// caption
Select Edit Network to open network modification window
///

The network graph is interactive. **Drag** from one scene node to another to create a new pair. **Click** an existing edge to remove it from the network. **Hover** over any edge to view its temporal baseline, perpendicular baseline, and quality score.

![Network Graph](fig/network_modify_light.gif#only-light){: .doc-img }
![Network Graph](fig/network_modify_dark.gif#only-dark){: .doc-img }
/// caption
Baseline–time graph showing the interferometric network. Click any edge to toggle it, or drag between nodes to add a new pair.
///

Edge colors reflect the pre-computed pair quality score — green edges are high quality, yellow are moderate, and red are poor. 
**Hover** over any edge to view its temporal baseline, perpendicular baseline, and quality score.


The network editor supports two workflows:

**Manual editing** — **click** any edge (interferogram pair) to toggle it active or removed.  **Drag** from one scene node to another to create a new pair. Click **Save** to persist the updated pair list to the job folder.

**Auto pair selection** — click **⚙ Parameters** to generate the network automatically from the scene stack:

| Parameter | Description |
|-----------|-------------|
| **Target Temporal Baselines** | Comma-separated target temporal separations (days) to form pairs around |
| **Tolerance** | Allowed deviation (days) from each target baseline |
| **Max Temporal** | Hard upper limit on temporal baseline (days) |
| **Max Perp. Baseline** | Hard upper limit on perpendicular baseline (m) |
| **Min Connections** | Minimum number of interferograms each scene must participate in |
| **Max Connections** | Maximum number of interferograms per scene |
| **Force Connected Network** | Add extra pairs to guarantee no isolated nodes |

**View Pairs** — lists all selected interferometric pairs with their temporal and perpendicular baseline values.

<!-- screenshot: view pairs -->
![View Pairs](fig/view_pairs_light.gif#only-light){: .doc-img style="width: 100%"}
![View Pairs](fig/view_pairs_dark.gif#only-dark){: .doc-img style="width: 100%"}
/// caption
List of selected interferometric pairs with baseline information.
///

---

## Decay Maps

Click **Decay Maps** to open the Coherence Decay Maps drawer. This overlays seasonal S1 Global Coherence maps on the main map, giving you a quick read on expected coherence at your site before submitting any jobs.

![Decay Maps Button](fig/decay_maps_button_light.gif#only-light){: .doc-img style="width: 100%"}
![Decay Maps Button](fig/decay_maps_button_dark.gif#only-dark){: .doc-img style="width: 100%"}
/// caption
The Decay Maps button in the downloader job panel.
///

Each available season and polarization is listed. Click any of the three band buttons to overlay it on the map:

| Band | Symbol | What it shows |
|------|--------|---------------|
| **1** | γ∞ PS floor | Permanent-scatterer coherence floor — the minimum coherence that persists regardless of time gap |
| **2** | γ0 initial coh | Initial coherence at acquisition — higher values indicate better short-baseline coherence |
| **3** | τ decay | Decorrelation time constant (days) — larger values mean coherence persists longer |

---



---

Once your job is added, head to the Processor panel to select interferometric pairs and submit them for processing.

[Processor](processor.md){.md-button}
