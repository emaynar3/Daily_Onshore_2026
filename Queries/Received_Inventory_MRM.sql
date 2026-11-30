/* ==============================================================
   MRM Received Inventory – Calendar Year to Date

   Source: KOSMOS.Ireland.vwMRM_DailyStatus
   Output: Data_Source/Received_Inventory_MRM.csv
   Feeds:  Daily Commercial Exec Report (TOOL = MRM): RECVD / TO GET

   RECVD = onshore-eligible charts whose Retrieval business function
   reached status RECVD (chart retrieved / received), received in the
   current calendar year (CODED_ON is the Retrieval status date), any
   Project Year - the same calendar-year basis as Daily_Onshore_Query.sql.

   One count per chart (GCM_PROJECT_CONTENT_KEY). A received chart has
   no coding type yet; the report attaches it to the first coding pass
   (FTC) of the matching commitment.

   Client / Review_Type / Review_Case use the exact mappings of the MRM
   section of Daily_Onshore_Query.sql so received volume joins the same
   commitment rows as the coding actuals. ISUHC is carried so the report
   can drop UHC work.
   ============================================================== */

DECLARE @today      DATE = CAST(GETDATE() AS DATE);
DECLARE @year_start DATE = DATEFROMPARTS(YEAR(@today), 1, 1);

/* ==============================================================
   One row per received chart
   ============================================================== */
;WITH Received AS (
    SELECT DISTINCT
        dss.GCM_PROJECT_CONTENT_KEY                                     AS ChartKey,
        dss.GCM_PROJECT_YEAR                                            AS Project_Year,
        dss.GCM_BUSINESS_SEGMENT                                        AS Segment,
        CASE
            WHEN dss.GCM_BUSINESS_SEGMENT = 'MCAID'
             AND dss.ISUHC = 1
                THEN COALESCE(dss.HP_CD, dss.ClientMapping)
            ELSE dss.ClientMapping
        END                                                             AS Client,
        dss.ISUHC                                                       AS ISUHC,
        dss.REVIEW_TYPE                                                 AS Program
    FROM KOSMOS.Ireland.vwMRM_DailyStatus dss WITH (NOLOCK)
    WHERE dss.Eligibility           = 'Onshore'
      AND dss.GCM_BUSS_FUNC_NAME    = 'Retrieval'
      AND dss.GCM_BUS_FUNC_STATUS   = 'RECVD'
      AND dss.CODED_ON             >= @year_start
      AND dss.CODED_ON             <  DATEADD(DAY, 1, @today)
)

/* ==============================================================
   Final Aggregation
   ============================================================== */
SELECT
    @today                                                              AS SnapshotDate,
    'MRM'                                                               AS Source,
    Project_Year,
    Segment,
    Client,
    ISUHC,
    Program,

    /* Review_Type - same mapping as Daily_Onshore_Query.sql */
    CASE
        WHEN Program IN ('CR','RACCR') THEN 'CR'
        WHEN Program IN ('HCR') THEN 'HCR'
        WHEN Program = 'PAF' THEN 'IOA'
        WHEN Program = 'HOUSECALLS' THEN 'Housecalls'
        WHEN Program IN (
            'ACARADV',
            'MARADVRET',
            'ACARADVRET',
            'OOARADVRET'
        ) THEN 'RADV'
        WHEN Program IN (
            'ACARET',
            'ACAHCRRET',
            'ACARADVRET',
            'MAHCRRET',
            'MARADVRET',
            'MARET',
            'OOACRRET',
            'OOARADVRET'
        ) THEN 'PHY'
        WHEN Program = 'STOR' THEN 'STOR'
        ELSE Program
    END                                                                 AS Review_Type,

    /* Review_Case - same mapping as Daily_Onshore_Query.sql */
    CASE
        WHEN Program IN ('CR','CRPL','RACCR')                       THEN 'Chart_Review'
        WHEN Program IN ('HCR','HCRPL')                             THEN 'HCR'
        WHEN Program = 'PAF'                                        THEN 'IOA'
        WHEN Program = 'HOUSECALLS'                                 THEN 'Housecalls'
        WHEN Program IN ('ACARADV','MARADVRET','ACARADVRET',
                         'OOARADVRET')                              THEN 'RADV'
        WHEN Program IN ('ACARET','ACAHCRRET','MAHCRRET',
                         'MARET','OOACRRET')                        THEN 'Chart_Review'
        WHEN Program = 'STOR'                                       THEN 'STOR'
        ELSE Program
    END                                                                 AS Review_Case,

    COUNT_BIG(*)                                                        AS Total_Received
FROM Received
GROUP BY
    Project_Year,
    Segment,
    Client,
    ISUHC,
    Program
ORDER BY
    Project_Year,
    Segment,
    Client,
    Program;
