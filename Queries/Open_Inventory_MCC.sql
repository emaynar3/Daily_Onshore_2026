/* ==============================================================
   MCC Open Inventory – Daily Snapshot
   MCC = Episource coding platform ("MCC Spark")

   Source: KOSMOS.Ireland.vwEpisourceCodingSummary
   Output: Data_Source/Open_Inventory_MCC.csv
   Feeds:  Daily Commercial Exec Report (TOOL = MCC):
           RECVD / OPEN / COMPLETED / COMPLETED MTD / COMPLETED PREV DAY

   One row per chart (ChartID) is kept (latest ChartLastModifiedDate,
   same de-duplication as the Episource section of
   Open_Inventory_MRM.sql), then charts are counted by status.

   STATUS GROUPS
   -------------
     Pending    0 - Pending                       created, not yet received
     Open       1 - Raw, 2 - L1 WIP               received, not yet coded
     Completed  3 - L1 Complete ... 9 - Delivered L1 coding finished
     Hold       10 - Hold                         received, on hold
     Other      any status not listed above       reported, never guessed

     Received = Open + Completed + Hold  (statuses 1 - 10)

   Created_Year (year of ChartCreatedDate) lets the report count
   Received on the calendar-year basis of the dashboard.

   L1_Finish_Date is carried for Completed charts only, so completions
   can be counted by date (since commitment start / MTD / previous
   business day) by the report.

   FILTERS mirror the existing Episource extracts
   (Daily_Onshore_Query.sql / Open_Inventory_MRM.sql):
     CodingLocation = 'Onshore', non-HEDIS, NLP System User excluded.
   L1User is NULL until a chart is assigned (Pending / Raw), so the NLP
   exclusion is written NULL-safe; `L1User <> 'NLP System User'` alone
   would silently drop every unassigned chart.

   Coding_Type uses the Episource mapping of Daily_Onshore_Query.sql so
   it lines up with the coding actuals and Onshore_Commitments_v2.xlsx.
   ============================================================== */

DECLARE @today            DATE = CAST(GETDATE() AS DATE);
DECLARE @min_project_year INT  = YEAR(@today) - 1;

/* ==============================================================
   One row per chart
   ============================================================== */
;WITH MCC_Ranked AS (
    SELECT
        cs.Status,
        CAST(cs.L1FinsihTimestamp AS DATE)                              AS L1_Finish_Date,
        YEAR(cs.ChartCreatedDate)                                       AS Created_Year,
        ISNULL(CAST(cs.ProjectYear     AS VARCHAR(10)),  '(Unknown)')   AS Project_Year,
        ISNULL(CAST(cs.BusinessSegment AS VARCHAR(100)), '(Unknown)')   AS BusinessSegment,
        ISNULL(CAST(cs.ClientName      AS VARCHAR(200)), '(Unknown)')   AS Client,
        ISNULL(CAST(cs.ChartType       AS VARCHAR(100)), '(Unknown)')   AS Program,

        CASE
            /* Case 1 - WellMed EMR CR eCW */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_EMR_CR_eCW',
                    '2026_ONS_EMR_CR_eCW_Prisma',
                    '2026_ONS_EMR_CR_Premier',
                    '2026_ONS_EMR_CR_WFMA',
                    '2026_ONS_EMR_CR_TR',
                    '1LR_dEMR_eCW',
                    '1LR_dEMR_WFMA',
                    'FL_1LR_dEMR_eCW'
                 )
                THEN 'L1 CR EMR- eCW'

            /* Case 2 - WellMed EMR CR */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_EMR_CR_THC',
                    '2026_ONS_EMR_CR_Hunt',
                    '2026_ONS_EMR_CR_UTHSCSA',
                    '2026_ONS_EMR_CR_FLMC',
                    '2026_ONS_EMR_CR_Gonzaba',
                    '2026_ONS_EMR_CR_CMA',
                    '2026_ONS_EMR_CR_Privia',
                    '2026_ONS_EMR_CR_Catalyst',
                    '1LR_dEMR_UTHSCSA',
                    '1LR_dEMR_THC',
                    '1LR_dEMR_CMA',
                    '1LR_dEMR_Privia',
                    '1LR_dEMR_Catalyst'
                 )
                THEN 'L1 CR EMR'

            /* Case 3 - WellMed ATT */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_ATT_Gonzaba',
                    '2026_ONS_ATT_CMA',
                    '2026_ONS_ATT_THC',
                    '2026_ONS_ATT_Privia',
                    '2026_ONS_ATT_Paper',
                    'ATT-THC',
                    'ATT-CMA',
                    'ATT-Privia'
                 )
                THEN 'L1 ATT'

            /* Case 4 - WellMed BH */
            WHEN cs.ProjectName IN (
                    'WellMed|MA Onshore BH Chart Review 2026|CRP|01260576',
                    'OptumCare WellMed|MA Onshore BH Chart Review 2025|CRP|01250933'
                 )
                THEN 'L1 BH'

            /* Case 5 - WellMed NLP Digital */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue = '2026_ONS_1LR_NLP_Digital'
                THEN 'L1 CR NLP- Digital'

            /* Case 6 - WellMed NLP PCP */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_1LR_NLP_PCP',
                    '1LR_NLP_PCP',
                    'FL_1LR_NLP_PCP'
                 )
                THEN 'L1 CR NLP- PCP'

            /* Case 7 - WellMed NLP HOS */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_1LR_NLP_HOSP',
                    '1LR_NLP_HOSP',
                    'FL_1LR_NLP_HOSP'
                 )
                THEN 'L1 CR NLP- HOS'

            /* Case 8 - WellMed NLP SPC */
            WHEN cs.ClientName LIKE '%WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_1LR_NLP_SPC',
                    '1LR_NLP_SPC',
                    'FL_1LR_NLP_SPC'
                 )
                THEN 'L1 CR NLP- SPC'

            /* Case 9 - WellMed / Optum FL DataQ */
            WHEN cs.ProjectName LIKE '%DataQ%'
                THEN 'DataQ'

            /* Default Episource coding type */
            ELSE ISNULL(cs.CodeCaptureMethodology, 'FTC')
        END                                                             AS Coding_Type,

        ROW_NUMBER() OVER (
            PARTITION BY cs.ChartID
            ORDER BY     cs.ChartLastModifiedDate DESC,
                         cs.L1FinsihTimestamp     DESC
        )                                                               AS RowNum

    FROM KOSMOS.Ireland.vwEpisourceCodingSummary cs WITH (NOLOCK)
    WHERE cs.CodingLocation              = 'Onshore'
      AND cs.ChartType                  <> 'HEDIS'
      AND cs.CodingScope                <> 'HEDIS'
      AND ISNULL(cs.L1User, N'')        <> N'NLP System User'
      AND cs.ChartID                    IS NOT NULL
      AND cs.ProjectYear                >= @min_project_year
),

/* ==============================================================
   Status groups
   ============================================================== */
MCC_Charts AS (
    SELECT
        Project_Year,
        BusinessSegment,
        Client,
        Program,
        Coding_Type,
        Status,
        CASE
            WHEN Status = '0 - Pending'                        THEN 'Pending'
            WHEN Status IN ('1 - Raw', '2 - L1 WIP')           THEN 'Open'
            WHEN Status IN (
                    '3 - L1 Complete',
                    '4 - L2 Backlog',
                    '5 - L2 WIP',
                    '6 - L2 Complete',
                    '7 - Master Audit',
                    '8 - Ready to Deliver',
                    '9 - Delivered'
                 )                                             THEN 'Completed'
            WHEN Status = '10 - Hold'                          THEN 'Hold'
            ELSE 'Other'
        END                                                     AS Status_Group,
        Created_Year,
        L1_Finish_Date
    FROM MCC_Ranked
    WHERE RowNum = 1
)

/* ==============================================================
   Final Aggregation
   ============================================================== */
SELECT
    @today                                                      AS SnapshotDate,
    'Episource'                                                 AS Source,
    'MCC'                                                       AS Tool,
    Project_Year,
    BusinessSegment,
    Client,
    Program,
    Program                                                     AS Review_Type,
    'Chart_Review'                                              AS Program_Bucket,
    Coding_Type,
    Status,
    Status_Group,
    Created_Year,
    CASE WHEN Status_Group = 'Completed' THEN L1_Finish_Date END AS L1_Finish_Date,
    COUNT_BIG(*)                                                AS Total_Charts
FROM MCC_Charts
GROUP BY
    Project_Year,
    BusinessSegment,
    Client,
    Program,
    Coding_Type,
    Status,
    Status_Group,
    Created_Year,
    CASE WHEN Status_Group = 'Completed' THEN L1_Finish_Date END
ORDER BY
    Project_Year,
    BusinessSegment,
    Client,
    Coding_Type,
    Status,
    L1_Finish_Date;
