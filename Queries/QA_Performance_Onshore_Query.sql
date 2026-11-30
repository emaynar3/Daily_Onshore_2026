/*=========================================================
  Parameters
=========================================================*/
DECLARE
    @StartDate DATE = '2026-01-01',
    @EndDate   DATE = '2026-12-31';


/*=========================================================
  Central program-to-review-type mapping

  Joining to this mapping also limits both sources to:
      CR, HCR, and PAF
=========================================================*/
WITH ProgramMap AS
(
    SELECT
        v.GCM_PROGRAM_NAME,
        v.Review_Type
    FROM
    (
        VALUES
            ('CR',  'PHY'),
            ('HCR', 'HCR'),
            ('PAF', 'IOA')
    ) AS v
    (
        GCM_PROGRAM_NAME,
        Review_Type
    )
),


/*=========================================================
  Combine raw Blind Review and AIER data

  Raw_Coding_Type is retained here, then normalized once
  in the next CTE.
=========================================================*/
RawData AS
(
    /*-----------------------------------------------------
      Source 1: Blind Review

      Case 1:
          MCARE / ACA
          Project year >= 2026
          HCC scoring
          V24, V28, or ACA scoring model

      Case 2:
          MCAID
          DX scoring
          No project-year restriction
          No scoring-model restriction
    -----------------------------------------------------*/
    SELECT
        'Blind_Review' AS [Source],
        'MRM' AS Vendor,

        m.Init_BusinessFunction AS Raw_Coding_Type,

        m.GCM_CLIENT_CD AS Client,
        m.GCM_PROJECT_YEAR AS Project_Year,
        m.GCM_BUSINESS_SEGMENT AS Segment,
        pm.Review_Type,

        CONVERT(CHAR(7), m.Coding_Complete_Date, 120)
            AS [Month],

        COALESCE(m.Coder_Valid, 0)
            AS Coder_Valid,

        COALESCE(m.Coder_Accuracy_den, 0)
            AS Coder_Accuracy_Den,

        COALESCE(m.Coder_Missed, 0)
            AS Coder_Missed,

        COALESCE(m.Coder_Completeness_den, 0)
            AS Coder_Completeness_Den

    FROM [Kosmos].[ChartOps].[MRM_CQA_Completed] AS m

    INNER JOIN ProgramMap AS pm
        ON pm.GCM_PROGRAM_NAME = m.GCM_PROGRAM_NAME

    WHERE
        m.Coding_Complete_Date >= @StartDate
        AND m.Coding_Complete_Date < DATEADD(DAY, 1, @EndDate)
        AND m.IU_Emp_Location = 'US'

        AND
        (
            /*---------------------------------------------
              Case 1: MCARE / ACA
            ---------------------------------------------*/
            (
                m.GCM_BUSINESS_SEGMENT IN ('MCARE', 'ACA')
                AND TRY_CONVERT(INT, m.GCM_PROJECT_YEAR) >= 2026
                AND m.Score_Type = 'HCC'
                AND m.Scoring_Model IN ('V24', 'V28', 'ACA')
            )

            OR

            /*---------------------------------------------
              Case 2: MCAID
            ---------------------------------------------*/
            (
                m.GCM_BUSINESS_SEGMENT = 'MCAID'
                AND m.Score_Type = 'DX'
            )
        )


    UNION ALL


    /*-----------------------------------------------------
      Source 2: AIER

      MCARE / ACA only
      No MCAID
      No project-year restriction
      No scoring-model restriction
    -----------------------------------------------------*/
    SELECT
        'AIER' AS [Source],
        'MRM' AS Vendor,

        a.Init_BusinessFunction AS Raw_Coding_Type,

        a.GCM_CLIENT_CD AS Client,
        a.GCM_PROJECT_YEAR AS Project_Year,
        a.GCM_BUSINESS_SEGMENT AS Segment,
        pm.Review_Type,

        CONVERT(CHAR(7), a.Coding_Complete_Date, 120)
            AS [Month],

        COALESCE(a.Coder_Valid, 0)
            AS Coder_Valid,

        COALESCE(a.Coder_Accuracy_den, 0)
            AS Coder_Accuracy_Den,

        COALESCE(a.Coder_Missed, 0)
            AS Coder_Missed,

        COALESCE(a.Coder_Completeness_den, 0)
            AS Coder_Completeness_Den

    FROM [Kosmos].[ChartOps].[MRM_CQA_AIER_Completed] AS a

    INNER JOIN ProgramMap AS pm
        ON pm.GCM_PROGRAM_NAME = a.GCM_PROGRAM_NAME

    WHERE
        a.Coding_Complete_Date >= @StartDate
        AND a.Coding_Complete_Date < DATEADD(DAY, 1, @EndDate)
        AND a.GCM_BUSINESS_SEGMENT IN ('MCARE', 'ACA')
        AND a.Score_Type = 'HCC'
        AND a.IU_Emp_Location = 'US'
),


/*=========================================================
  Centralized Coding_Type logic

  Blind Review:
      SLR    -> SLR
      Coding -> FTC

  AIER:
      All identified AIER coding-business-function values
      are reported as 1AIER.
=========================================================*/
BaseData AS
(
    SELECT
        [Source],
        Vendor,

        CASE
            WHEN [Source] = 'Blind_Review'
                 AND UPPER(LTRIM(RTRIM(Raw_Coding_Type))) LIKE 'SLR%'
                THEN 'SLR'

            WHEN [Source] = 'Blind_Review'
                 AND UPPER(LTRIM(RTRIM(Raw_Coding_Type))) LIKE 'CODING%'
                THEN 'FTC'

            WHEN [Source] = 'AIER'
                THEN '1AIER'

            /* Retain unexpected Blind Review values for QA */
            ELSE NULLIF(LTRIM(RTRIM(Raw_Coding_Type)), '')
        END AS Coding_Type,

        Client,
        Project_Year,
        Segment,
        Review_Type,
        [Month],

        Coder_Valid,
        Coder_Accuracy_Den,
        Coder_Missed,
        Coder_Completeness_Den

    FROM RawData
),


/*=========================================================
  Monthly totals by requested reporting dimensions
=========================================================*/
MonthlyTotals AS
(
    SELECT
        [Source],
        Vendor,
        Coding_Type,
        Client,
        Project_Year,
        Segment,
        Review_Type,
        [Month],

        SUM(Coder_Valid)
            AS Total_Valid,

        SUM(Coder_Accuracy_Den)
            AS Total_Accuracy_Den,

        SUM(Coder_Missed)
            AS Total_Missed,

        SUM(Coder_Completeness_Den)
            AS Total_Completeness_Den

    FROM BaseData

    GROUP BY
        [Source],
        Vendor,
        Coding_Type,
        Client,
        Project_Year,
        Segment,
        Review_Type,
        [Month]
)


/*=========================================================
  Final output
=========================================================*/
SELECT
    [Source],
    Vendor,
    Coding_Type,
    Client,
    Project_Year,
    Segment,
    Review_Type,
    [Month],
    Total_Valid,
    Total_Accuracy_Den,
    Total_Missed,
    Total_Completeness_Den

FROM MonthlyTotals

ORDER BY
    [Source],
    Vendor,
    Client,
    Project_Year,
    Segment,
    Coding_Type,
    Review_Type,
    [Month];