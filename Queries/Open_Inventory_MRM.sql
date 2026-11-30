/* ==============================================================
   HISTORICAL OPEN INVENTORY DAILY AGING TREND
   ==============================================================

   SOURCES
   -------
   1. MRM
   2. AIE
   3. Episource

   SNAPSHOT WINDOW
   ---------------
   MRM / AIE:
       5-day lookback + today = 6 snapshots

   Episource:
       CURRENT SNAPSHOT ONLY

   ==============================================================
   SOURCE 1 - MRM
   ==============================================================

   Item Key:
       GCM_PROJ_CONT_BUS_FUNC_VEN_KEY

   Open statuses:
       CREATED
       ASSIGNED
       INPROGRESS
       ESCALATED

   Historical status dates:
       CREATED     -> CREATE_DATE_TIME
       ASSIGNED    -> ASSIGNED_DATE_TIME
       Other       -> CODED_ON
                      ASSIGNED_DATE_TIME fallback
                      CREATE_DATE_TIME fallback

   Client:
       MCAID + ISUHC = 1
           HP_CD first
           ClientMapping fallback
       Otherwise
           ClientMapping

   Coding_Type:
       CVQA    -> CV
       CODING  -> FTC
       SLR     -> SLR
       CV      -> CV
       Else    -> GCM_BUSS_FUNC_NAME


   ==============================================================
   SOURCE 2 - AIE
   ==============================================================

   Item Key:
       CRP_HCC_WI_KEY

   Open statuses:
       CREATED
       ASSIGNED
       EVAL READY
       NEW
       ESCALATED

   Historical status date:
       MODIFY_DATE_TIME
       CREATE_DATE_TIME fallback

   Coding_Type:
       CODING_TYPE


   ==============================================================
   SOURCE 3 - EPISOURCE
   ==============================================================

   Item Key:
       ChartID

   CURRENT OPEN INVENTORY DEFINITION:

       ChartCreatedDate >= 2026-01-01
       ChartCreatedDate <  2027-01-01
       DeliveredTimestamp IS NULL

   Status is intentionally NOT used.

   Rationale:
       DeliveredTimestamp is the authoritative open/closed
       indicator for the current Episource inventory.

   Validated current open volume:
       395,794 distinct ChartIDs

   Episource snapshot:
       TODAY ONLY

   Episource age:
       SnapshotDate - ChartCreatedDate

   Coding_Type:
       Existing Episource mapping.

   ==============================================================

   OUTPUT SCHEMA
   -------------

       SnapshotDate
       Source
       Project_Year
       BusinessSegment
       Client
       Coding_Type
       Program
       Review_Type
       Program_Bucket
       Eligibility
       SLA_Days
       Total_Open_BC
       Avg_DaysOld
       Min_DaysOld
       Max_DaysOld
       Total_Under_SLA
       Total_AtOrOver_SLA

   ============================================================== */


/* ==============================================================
   PARAMETERS
   ============================================================== */

DECLARE @sla_days       INT = 20;

/*
   5-day lookback + today = 6 MRM/AIE snapshots.
*/
DECLARE @lookback_days  INT = 5;

/*
   Historical item/event lookback.
*/
DECLARE @item_lookback  INT = 365;


/* ==============================================================
   DATES
   ============================================================== */

DECLARE @today DATE =
    CAST(GETDATE() AS DATE);

DECLARE @start_date DATE =
    DATEADD(
        DAY,
        -@lookback_days,
        @today
    );

DECLARE @report_end DATETIME2(0) =
    DATEADD(
        DAY,
        1,
        CAST(
            @today AS DATETIME2(0)
        )
    );

DECLARE @event_start DATETIME2(0) =
    CAST(
        DATEADD(
            DAY,
            -@item_lookback,
            @start_date
        ) AS DATETIME2(0)
    );


/* ==============================================================
   DATE SPINE
   MRM / AIE ONLY
   ============================================================== */

;WITH DateSpine AS (

    SELECT
        @start_date AS SnapshotDate,

        DATEADD(
            DAY,
            1,
            CAST(
                @start_date
                AS DATETIME2(0)
            )
        ) AS SnapshotCutoff

    UNION ALL

    SELECT
        DATEADD(
            DAY,
            1,
            SnapshotDate
        ),

        DATEADD(
            DAY,
            1,
            SnapshotCutoff
        )

    FROM DateSpine

    WHERE SnapshotDate < @today
),


/* ==============================================================
   ==============================================================
   SOURCE 1 - MRM
   ==============================================================
   ============================================================== */

MRM_Source AS (

    SELECT

        CAST(
            dss.GCM_PROJ_CONT_BUS_FUNC_VEN_KEY
            AS VARCHAR(200)
        ) AS ItemKey,

        dss.GCM_BUS_FUNC_STATUS AS Status,

        dss.IsCurrentStatus,

        dss.IsCurrentFunctionStatus,

        /*
           Historical status timestamp.
        */
        CASE

            WHEN dss.GCM_BUS_FUNC_STATUS = 'CREATED'
                THEN CAST(
                    dss.CREATE_DATE_TIME
                    AS DATETIME2(0)
                )

            WHEN dss.GCM_BUS_FUNC_STATUS = 'ASSIGNED'
                THEN CAST(
                    COALESCE(
                        dss.ASSIGNED_DATE_TIME,
                        dss.CREATE_DATE_TIME
                    )
                    AS DATETIME2(0)
                )

            ELSE
                CAST(
                    COALESCE(
                        dss.CODED_ON,
                        dss.ASSIGNED_DATE_TIME,
                        dss.CREATE_DATE_TIME
                    )
                    AS DATETIME2(0)
                )

        END AS StatusDateTime,

        CAST(
            dss.CREATE_DATE_TIME
            AS DATETIME2(0)
        ) AS CreatedDateTime,

        ISNULL(
            CAST(
                dss.GCM_PROJECT_YEAR
                AS VARCHAR(10)
            ),
            '(Unknown)'
        ) AS Project_Year,

        ISNULL(
            CAST(
                dss.GCM_BUSINESS_SEGMENT
                AS VARCHAR(100)
            ),
            '(Unknown)'
        ) AS BusinessSegment,

        /*
           MRM Client logic.
        */
        CASE

            WHEN dss.GCM_BUSINESS_SEGMENT = 'MCAID'
             AND dss.ISUHC = 1

            THEN COALESCE(

                NULLIF(
                    LTRIM(
                        RTRIM(
                            CAST(
                                dss.HP_CD
                                AS VARCHAR(100)
                            )
                        )
                    ),
                    ''
                ),

                NULLIF(
                    LTRIM(
                        RTRIM(
                            CAST(
                                dss.ClientMapping
                                AS VARCHAR(100)
                            )
                        )
                    ),
                    ''
                ),

                '(Unknown)'
            )

            ELSE COALESCE(

                NULLIF(
                    LTRIM(
                        RTRIM(
                            CAST(
                                dss.ClientMapping
                                AS VARCHAR(100)
                            )
                        )
                    ),
                    ''
                ),

                '(Unknown)'
            )

        END AS Client,

        /*
           MRM Coding Type.
        */
        CASE

            WHEN dss.GCM_BUSS_FUNC_NAME = 'CVQA'
                THEN 'CV'

            WHEN dss.GCM_BUSS_FUNC_NAME = 'CODING'
                THEN 'FTC'

            WHEN dss.GCM_BUSS_FUNC_NAME = 'SLR'
                THEN 'SLR'

            WHEN dss.GCM_BUSS_FUNC_NAME = 'CV'
                THEN 'CV'

            ELSE COALESCE(
                NULLIF(
                    LTRIM(
                        RTRIM(
                            CAST(
                                dss.GCM_BUSS_FUNC_NAME
                                AS VARCHAR(100)
                            )
                        )
                    ),
                    ''
                ),
                '(Unknown)'
            )

        END AS Coding_Type,

        ISNULL(
            CAST(
                dss.REVIEW_TYPE
                AS VARCHAR(100)
            ),
            '(Unknown)'
        ) AS Program,

        ISNULL(
            CAST(
                dss.eligibility
                AS VARCHAR(100)
            ),
            '(Unknown)'
        ) AS Eligibility

    FROM kosmos.[Ireland].[vwMRM_DailyStatus] dss WITH (NOLOCK)

    WHERE dss.REVIEW_TYPE IN (
        'CR',
        'HCR',
        'PAF',
        'HOUSECALLS',
        'ACARADV',
        'MARADVRET'
    )

    AND dss.GCM_BUS_FUNC_STATUS IS NOT NULL

    AND dss.CREATE_DATE_TIME IS NOT NULL

    /*
       Historical event boundary.
    */
    AND (
           dss.CREATE_DATE_TIME >= @event_start
        OR dss.ASSIGNED_DATE_TIME >= @event_start
        OR dss.CODED_ON >= @event_start

        OR (
               dss.CREATE_DATE_TIME < @event_start

           AND (
                   dss.ASSIGNED_DATE_TIME IS NULL
                OR dss.ASSIGNED_DATE_TIME < @event_start
           )

           AND (
                   dss.CODED_ON IS NULL
                OR dss.CODED_ON < @event_start
           )
        )
    )

    /*
       Exclude future events.
    */
    AND (
           dss.CREATE_DATE_TIME < @report_end
        OR dss.ASSIGNED_DATE_TIME < @report_end
        OR dss.CODED_ON < @report_end
    )

    AND dss.eligibility = 'Onshore'
),


/* ==============================================================
   MRM STATUS EVENTS
   ============================================================== */

MRM_StatusEvents AS (

    SELECT
        ItemKey,

        Status,

        IsCurrentStatus,

        IsCurrentFunctionStatus,

        StatusDateTime,

        CreatedDateTime,

        Project_Year,

        BusinessSegment,

        Client,

        Coding_Type,

        Program,

        Eligibility,

        ROW_NUMBER() OVER (
            PARTITION BY
                ItemKey,
                Status,
                StatusDateTime

            ORDER BY
                IsCurrentStatus DESC,
                IsCurrentFunctionStatus DESC
        ) AS EventRow

    FROM MRM_Source

    WHERE ItemKey IS NOT NULL
      AND StatusDateTime IS NOT NULL
),


/* ==============================================================
   MRM STATUS INTERVALS
   ============================================================== */

MRM_Intervals AS (

    SELECT
        ItemKey,

        Status,

        CreatedDateTime,

        StatusDateTime AS OpenFromDateTime,

        LEAD(
            StatusDateTime
        ) OVER (
            PARTITION BY
                ItemKey

            ORDER BY
                StatusDateTime,
                Status
        ) AS OpenToDateTime,

        Project_Year,

        BusinessSegment,

        Client,

        Coding_Type,

        Program,

        Eligibility

    FROM MRM_StatusEvents

    WHERE EventRow = 1
),


/* ==============================================================
   MRM OPEN INTERVALS
   ============================================================== */

MRM_OpenIntervals AS (

    SELECT
        ItemKey,

        CreatedDateTime,

        OpenFromDateTime,

        OpenToDateTime,

        Project_Year,

        BusinessSegment,

        Client,

        Coding_Type,

        Program,

        Eligibility,

        'MRM' AS Source

    FROM MRM_Intervals

    WHERE Status IN (
        'CREATED',
        'ASSIGNED',
        'INPROGRESS',
        'ESCALATED'
    )

    AND OpenFromDateTime < @report_end

    AND (
           OpenToDateTime IS NULL
        OR OpenToDateTime >
           CAST(
               @start_date
               AS DATETIME2(0)
           )
    )
),


/* ==============================================================
   ==============================================================
   SOURCE 2 - AIE
   ==============================================================
   ============================================================== */

AIE_Source AS (

    SELECT

        CAST(
            ds.CRP_HCC_WI_KEY
            AS VARCHAR(200)
        ) AS ItemKey,

        ds.CRP_STATUS AS Status,

        CAST(
            COALESCE(
                ds.MODIFY_DATE_TIME,
                ds.CREATE_DATE_TIME
            )
            AS DATETIME2(0)
        ) AS StatusDateTime,

        CAST(
            ds.CREATE_DATE_TIME
            AS DATETIME2(0)
        ) AS CreatedDateTime,

        ISNULL(
            CAST(
                ds.GCM_PROJECT_YEAR
                AS VARCHAR(10)
            ),
            '(Unknown)'
        ) AS Project_Year,

        ISNULL(
            CAST(
                ds.GCM_BUSINESS_SEGMENT
                AS VARCHAR(100)
            ),
            '(Unknown)'
        ) AS BusinessSegment,

        ISNULL(
            NULLIF(
                LTRIM(
                    RTRIM(
                        CAST(
                            ds.GCM_CLIENT_CD
                            AS VARCHAR(100)
                        )
                    )
                ),
                ''
            ),
            '(Unknown)'
        ) AS Client,

        /*
           AIE Coding Type.
        */
        ISNULL(
            NULLIF(
                LTRIM(
                    RTRIM(
                        CAST(
                            ds.CODING_TYPE
                            AS VARCHAR(100)
                        )
                    )
                ),
                ''
            ),
            '(Unknown)'
        ) AS Coding_Type,

        ISNULL(
            CAST(
                ds.GCM_PROGRAM_NAME
                AS VARCHAR(100)
            ),
            '(Unknown)'
        ) AS Program,

        ISNULL(
            CAST(
                ds.eligibility
                AS VARCHAR(100)
            ),
            '(Unknown)'
        ) AS Eligibility

    FROM kosmos.[Ireland].[vwMRM_DailyStatusAIE] ds WITH (NOLOCK)

    WHERE ds.GCM_PROGRAM_NAME IN (
        'CR',
        'HCR',
        'PAF'
    )

    AND ds.GCM_PROJECT_YEAR >= 2025

    AND ds.CRP_STATUS IS NOT NULL

    AND ds.CREATE_DATE_TIME IS NOT NULL

    /*
       Historical event boundary.
    */
    AND (
           ds.MODIFY_DATE_TIME >= @event_start
        OR ds.CREATE_DATE_TIME >= @event_start

        OR (
               ds.MODIFY_DATE_TIME < @event_start
           AND ds.CREATE_DATE_TIME < @event_start
        )
    )

    /*
       Exclude future events.
    */
    AND COALESCE(
            ds.MODIFY_DATE_TIME,
            ds.CREATE_DATE_TIME
        ) < @report_end

    AND ds.eligibility = 'Onshore'
),


/* ==============================================================
   AIE STATUS EVENTS
   ============================================================== */

AIE_StatusEvents AS (

    SELECT
        ItemKey,

        Status,

        StatusDateTime,

        CreatedDateTime,

        Project_Year,

        BusinessSegment,

        Client,

        Coding_Type,

        Program,

        Eligibility,

        ROW_NUMBER() OVER (
            PARTITION BY
                ItemKey,
                Status,
                StatusDateTime

            ORDER BY
                StatusDateTime DESC
        ) AS EventRow

    FROM AIE_Source

    WHERE ItemKey IS NOT NULL
      AND StatusDateTime IS NOT NULL
),


/* ==============================================================
   AIE STATUS INTERVALS
   ============================================================== */

AIE_Intervals AS (

    SELECT
        ItemKey,

        Status,

        CreatedDateTime,

        StatusDateTime AS OpenFromDateTime,

        LEAD(
            StatusDateTime
        ) OVER (
            PARTITION BY
                ItemKey

            ORDER BY
                StatusDateTime,
                Status
        ) AS OpenToDateTime,

        Project_Year,

        BusinessSegment,

        Client,

        Coding_Type,

        Program,

        Eligibility

    FROM AIE_StatusEvents

    WHERE EventRow = 1
),


/* ==============================================================
   AIE OPEN INTERVALS
   ============================================================== */

AIE_OpenIntervals AS (

    SELECT
        ItemKey,

        CreatedDateTime,

        OpenFromDateTime,

        OpenToDateTime,

        Project_Year,

        BusinessSegment,

        Client,

        Coding_Type,

        Program,

        Eligibility,

        'MRM' AS Source

    FROM AIE_Intervals

    WHERE Status IN (
        'CREATED',
        'ASSIGNED',
        'EVAL READY',
        'NEW',
        'ESCALATED'
    )

    AND OpenFromDateTime < @report_end

    AND (
           OpenToDateTime IS NULL
        OR OpenToDateTime >
           CAST(
               @start_date
               AS DATETIME2(0)
           )
    )
),


/* ==============================================================
   ==============================================================
   SOURCE 3 - EPISOURCE
   CURRENT INVENTORY ONLY
   ==============================================================
   ============================================================== */


/* --------------------------------------------------------------
   Episource current 2026 open charts.

   Business rule:

       ChartCreatedDate >= 2026-01-01
       AND ChartCreatedDate <  2027-01-01
       AND DeliveredTimestamp IS NULL

   Status is intentionally ignored.

   One row per ChartID is enforced with ROW_NUMBER().
   -------------------------------------------------------------- */

Episource_Current_Ranked AS (

    SELECT
        CAST(
            cs.ChartID
            AS VARCHAR(200)
        ) AS ItemKey,

        CAST(
            cs.ChartCreatedDate
            AS DATETIME2(0)
        ) AS ChartCreatedDate,

        ISNULL(
            CAST(
                cs.BusinessSegment
                AS VARCHAR(100)
            ),
            '(Unknown)'
        ) AS BusinessSegment,

        ISNULL(
            CAST(
                cs.ClientName
                AS VARCHAR(200)
            ),
            '(Unknown)'
        ) AS Client,

        /*
           Episource Coding Type.
        */
        CASE

            WHEN cs.ClientName LIKE 'WellMed%'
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

            WHEN cs.ClientName LIKE 'WellMed%'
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

            WHEN cs.ClientName LIKE 'WellMed%'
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

            WHEN cs.ProjectName IN (
                    'WellMed|MA Onshore BH Chart Review 2026|CRP|01260576',
                    'OptumCare WellMed|MA Onshore BH Chart Review 2025|CRP|01250933'
                 )
                THEN 'L1 BH'

            WHEN cs.ClientName LIKE 'WellMed%'
             AND cs.SubQueue = '2026_ONS_1LR_NLP_Digital'
                THEN 'L1 CR NLP- Digital'

            WHEN cs.ClientName LIKE 'WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_1LR_NLP_PCP',
                    '1LR_NLP_PCP',
                    'FL_1LR_NLP_PCP'
                 )
                THEN 'L1 CR NLP- PCP'

            WHEN cs.ClientName LIKE 'WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_1LR_NLP_HOSP',
                    '1LR_NLP_HOSP',
                    'FL_1LR_NLP_HOSP'
                 )
                THEN 'L1 CR NLP- HOS'

            WHEN cs.ClientName LIKE 'WellMed%'
             AND cs.SubQueue IN (
                    '2026_ONS_1LR_NLP_SPC',
                    '1LR_NLP_SPC',
                    'FL_1LR_NLP_SPC'
                 )
                THEN 'L1 CR NLP- SPC'

            WHEN cs.ProjectName IN (
                    'WellMed|MA Onshore DataQ 2026|CRP|01260120',
                    'Optum FL|MA Onshore DataQ 2026|CRP|01260127N/A',
                    'OptumCare WellMed|Onshore DataQ 2025|CRP|01250152',
                    'Optum FL|Onshore DataQ 2025|CRP|01250268'
                 )
                THEN 'DataQ'

            ELSE ISNULL(
                cs.CodeCaptureMethodology,
                'FTC'
            )

        END AS Coding_Type,

        ISNULL(
            CAST(
                cs.ChartType
                AS VARCHAR(100)
            ),
            '(Unknown)'
        ) AS Program,

        ISNULL(
            CAST(
                cs.ProjectYear
                AS VARCHAR(10)
            ),
            '(Unknown)'
        ) AS Project_Year,

        CodingLocation AS Eligibility,

        ROW_NUMBER() OVER (
            PARTITION BY
                cs.ChartID

            ORDER BY
                cs.ChartLastModifiedDate DESC,
                cs.L1FinsihTimestamp DESC
        ) AS RowNum

    FROM KOSMOS.Ireland.vwEpisourceCodingSummary cs WITH (NOLOCK)

    WHERE cs.CodingLocation = 'Onshore'

      AND cs.ChartType <> 'HEDIS'

      AND cs.CodingScope <> 'HEDIS'

      AND cs.L1User <> 'NLP System User'

      AND cs.ChartID IS NOT NULL

      /*
         2026 calendar-year inventory.
      */
      AND cs.ChartCreatedDate >= '20260101'

      AND cs.ChartCreatedDate < '20270101'

      /*
         DeliveredTimestamp is the authoritative close condition.
      */
      AND cs.DeliveredTimestamp IS NULL
),


/* --------------------------------------------------------------
   Episource Current Inventory

   One row per ChartID.
   SnapshotDate = today only.
   -------------------------------------------------------------- */

Episource_Current AS (

    SELECT
        @today AS SnapshotDate,

        'Episource' AS Source,

        ItemKey,

        Project_Year,

        BusinessSegment,

        Client,

        Coding_Type,

        Program,

        Eligibility,

        /*
           Current inventory age starts from ChartCreatedDate.
        */
        DATEDIFF(
            DAY,
            CAST(
                ChartCreatedDate
                AS DATE
            ),
            @today
        ) AS DaysOld_AtSnapshot

    FROM Episource_Current_Ranked

    WHERE RowNum = 1
),


/* ==============================================================
   MRM / AIE POINT-IN-TIME INVENTORY
   ============================================================== */

MRM_AIE_Inventory AS (

    SELECT
        d.SnapshotDate,

        i.Source,

        i.ItemKey,

        i.Project_Year,

        i.BusinessSegment,

        i.Client,

        i.Coding_Type,

        i.Program,

        i.Eligibility,

        DATEDIFF(
            DAY,

            CAST(
                i.CreatedDateTime
                AS DATE
            ),

            d.SnapshotDate
        ) AS DaysOld_AtSnapshot

    FROM DateSpine d

    INNER JOIN (

        SELECT
            ItemKey,
            CreatedDateTime,
            OpenFromDateTime,
            OpenToDateTime,

            Project_Year,
            BusinessSegment,
            Client,
            Coding_Type,
            Program,
            Eligibility,
            Source

        FROM MRM_OpenIntervals

        UNION ALL

        SELECT
            ItemKey,
            CreatedDateTime,
            OpenFromDateTime,
            OpenToDateTime,

            Project_Year,
            BusinessSegment,
            Client,
            Coding_Type,
            Program,
            Eligibility,
            Source

        FROM AIE_OpenIntervals

    ) i

        ON i.OpenFromDateTime < d.SnapshotCutoff

       AND (
              i.OpenToDateTime IS NULL
           OR i.OpenToDateTime >
              d.SnapshotCutoff
       )
),


/* ==============================================================
   COMBINE MRM/AIE HISTORICAL + EPISOURCE CURRENT
   ============================================================== */

InventoryAll AS (

    SELECT
        SnapshotDate,

        Source,

        ItemKey,

        Project_Year,

        BusinessSegment,

        Client,

        Coding_Type,

        Program,

        Eligibility,

        DaysOld_AtSnapshot

    FROM MRM_AIE_Inventory

    UNION ALL

    SELECT
        SnapshotDate,

        Source,

        ItemKey,

        Project_Year,

        BusinessSegment,

        Client,

        Coding_Type,

        Program,

        Eligibility,

        DaysOld_AtSnapshot

    FROM Episource_Current
),


/* ==============================================================
   REPORTING LABELS
   ============================================================== */

LabeledInventory AS (

    SELECT
        SnapshotDate,

        Source,

        ItemKey,

        Project_Year,

        BusinessSegment,

        Client,

        Coding_Type,

        Program,

        CASE
            WHEN Program IN (
                'CR',
                'CRPL'
            )
                THEN 'PHY'

            WHEN Program IN (
                'HCR',
                'HCRPL'
            )
                THEN 'HCR'

            WHEN Program = 'PAF'
                THEN 'IOA'

            WHEN Program = 'HOUSECALLS'
                THEN 'Housecalls'

            WHEN Program IN (
                'ACARADV',
                'MARADVRET'
            )
                THEN 'RADV'

            ELSE 'Physician'

        END AS Review_Type,

        CASE
            WHEN Program IN (
                'CR',
                'CRPL',
                'HCR',
                'HCRPL'
            )
                THEN 'Chart_Review'

            WHEN Program = 'PAF'
                THEN 'IOA'

            WHEN Program = 'HOUSECALLS'
                THEN 'Housecalls'

            WHEN Program IN (
                'ACARADV',
                'MARADVRET'
            )
                THEN 'RADV'

            ELSE 'Chart_Review'

        END AS Program_Bucket,

        Eligibility,

        DaysOld_AtSnapshot

    FROM InventoryAll
)


/* ==============================================================
   FINAL AGGREGATION
   ============================================================== */

SELECT
    SnapshotDate,

    Source,

    Project_Year,

    BusinessSegment,

    Client,

    Coding_Type,

    Program,

    Review_Type,

    Program_Bucket,

    Eligibility,

    @sla_days AS SLA_Days,

    COUNT_BIG(*) AS Total_Open_BC,

    AVG(
        CAST(
            DaysOld_AtSnapshot
            AS DECIMAL(19,6)
        )
    ) AS Avg_DaysOld,

    MIN(
        DaysOld_AtSnapshot
    ) AS Min_DaysOld,

    MAX(
        DaysOld_AtSnapshot
    ) AS Max_DaysOld,

    SUM(
        CASE
            WHEN DaysOld_AtSnapshot < @sla_days
                THEN CAST(1 AS BIGINT)
            ELSE CAST(0 AS BIGINT)
        END
    ) AS Total_Under_SLA,

    SUM(
        CASE
            WHEN DaysOld_AtSnapshot >= @sla_days
                THEN CAST(1 AS BIGINT)
            ELSE CAST(0 AS BIGINT)
        END
    ) AS Total_AtOrOver_SLA

FROM LabeledInventory

GROUP BY
    SnapshotDate,

    Source,

    Project_Year,

    BusinessSegment,

    Client,

    Coding_Type,

    Program,

    Review_Type,

    Program_Bucket,

    Eligibility

ORDER BY
    SnapshotDate,

    Source,

    Project_Year,

    BusinessSegment,

    Client,

    Coding_Type,

    Program,

    Eligibility

OPTION (
    MAXRECURSION 100
);