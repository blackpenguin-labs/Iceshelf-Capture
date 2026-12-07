"""XML document generators for eSCL Capabilities and Status responses."""

from __future__ import annotations

from tests.escl_sim_types import PWG_NS, SCAN_NS


def make_scanner_capabilities_xml() -> str:
    """Generate minimal valid eSCL ScannerCapabilities XML document."""
    res_block = "".join(
        f"              <scan:DiscreteResolution>\n"
        f"                <scan:XResolution>{dpi}</scan:XResolution>\n"
        f"                <scan:YResolution>{dpi}</scan:YResolution>\n"
        f"              </scan:DiscreteResolution>\n"
        for dpi in (100, 200, 300, 600)
    )
    profile = (
        f"      <scan:MinWidth>300</scan:MinWidth>\n"
        f"      <scan:MinHeight>300</scan:MinHeight>\n"
        f"      <scan:MaxWidth>2550</scan:MaxWidth>\n"
        f"      <scan:MaxHeight>4200</scan:MaxHeight>\n"
        f"      <scan:SettingProfiles>\n"
        f"        <scan:SettingProfile>\n"
        f"          <scan:ColorModes>\n"
        f"            <scan:ColorMode>BlackAndWhite1</scan:ColorMode>\n"
        f"            <scan:ColorMode>Grayscale8</scan:ColorMode>\n"
        f"            <scan:ColorMode>RGB24</scan:ColorMode>\n"
        f"          </scan:ColorModes>\n"
        f"          <scan:SupportedResolutions>\n"
        f"            <scan:DiscreteResolutions>\n"
        f"{res_block}"
        f"            </scan:DiscreteResolutions>\n"
        f"          </scan:SupportedResolutions>\n"
        f"          <scan:DocumentFormats>\n"
        f"            <pwg:DocumentFormat>application/pdf</pwg:DocumentFormat>\n"
        f"            <scan:DocumentFormatExt>application/pdf</scan:DocumentFormatExt>\n"
        f"          </scan:DocumentFormats>\n"
        f"        </scan:SettingProfile>\n"
        f"      </scan:SettingProfiles>\n"
    )

    return (
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<scan:ScannerCapabilities xmlns:scan="{SCAN_NS}" xmlns:pwg="{PWG_NS}">\n'
        f"  <pwg:Version>2.0</pwg:Version>\n"
        f"  <pwg:MakeAndModel>Simulated eSCL Scanner</pwg:MakeAndModel>\n"
        f"  <scan:Adf>\n"
        f"    <scan:AdfSimplexInputCaps>\n{profile}    </scan:AdfSimplexInputCaps>\n"
        f"    <scan:AdfDuplexInputCaps>\n{profile}    </scan:AdfDuplexInputCaps>\n"
        f"    <scan:FeederCapacity>499</scan:FeederCapacity>\n"
        f"  </scan:Adf>\n"
        f"</scan:ScannerCapabilities>\n"
    )


def make_scanner_status_xml(
    pwg_state: str,
    adf_state: str,
    job_info: tuple[str, str, int, list[str] | None] | None = None,
    *,
    duplicate_job_info: bool = False,
) -> str:
    """Generate valid eSCL ScannerStatus XML document."""
    jobs_inner = ""
    if job_info is not None:
        job_uri, job_state, images_completed, reasons = job_info
        reasons_xml = ""
        if reasons:
            items = "".join(
                f"        <pwg:JobStateReason>{r}</pwg:JobStateReason>\n" for r in reasons
            )
            reasons_xml = f"      <pwg:JobStateReasons>\n{items}      </pwg:JobStateReasons>\n"

        one_job = (
            f"    <scan:JobInfo>\n"
            f"      <pwg:JobUri>{job_uri}</pwg:JobUri>\n"
            f"      <pwg:JobState>{job_state}</pwg:JobState>\n"
            f"      <pwg:ImagesCompleted>{images_completed}</pwg:ImagesCompleted>\n"
            f"{reasons_xml}"
            f"    </scan:JobInfo>\n"
        )
        jobs_inner = one_job * (2 if duplicate_job_info else 1)

    jobs_tag = f"  <scan:Jobs>\n{jobs_inner}  </scan:Jobs>" if jobs_inner else "  <scan:Jobs/>"
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<scan:ScannerStatus xmlns:scan="{SCAN_NS}" xmlns:pwg="{PWG_NS}">\n'
        f"  <pwg:Version>2.0</pwg:Version>\n"
        f"  <pwg:State>{pwg_state}</pwg:State>\n"
        f"  <scan:AdfState>{adf_state}</scan:AdfState>\n"
        f"{jobs_tag}\n"
        f"</scan:ScannerStatus>\n"
    )
